//! Live upload progress. The detached worker records how far a snapshot upload
//! is in a small file next to the workspace's state.json; `status` and
//! `offload-here --follow`, which are other processes, read and render it.
use super::*;
use std::collections::{HashMap, VecDeque};
use std::time::{SystemTime, UNIX_EPOCH};

pub const FILE: &str = "upload-progress.json";
/// The live speed follows this many seconds of recent history.
const WINDOW_SECONDS: f64 = 5.0;
const WRITE_INTERVAL: Duration = Duration::from_secs(1);
/// Without an acknowledged byte (or, after the upload, a sign of life from the
/// worker) for this long, the transfer is reported as stalled.
pub const STALL_SECONDS: f64 = 30.0;

// ---- Pure arithmetic and formatting -------------------------------------

/// Whole percent, rounded down so 100 means every byte.
pub fn percent(sent: u64, total: u64) -> u64 {
    if total == 0 {
        return 0;
    }
    (sent.min(total) as u128 * 100 / total as u128) as u64
}

pub fn bar(percent: u64, width: usize, unicode: bool) -> String {
    let filled = (percent.min(100) as usize * width) / 100;
    let (full, empty) = if unicode { ('█', '░') } else { ('#', '-') };
    let mut text = String::from("[");
    text.extend(std::iter::repeat_n(full, filled));
    text.extend(std::iter::repeat_n(empty, width - filled));
    text.push(']');
    text
}

fn unit(bytes: f64) -> (f64, &'static str) {
    const KIB: f64 = 1024.0;
    if bytes < KIB {
        (1.0, "B")
    } else if bytes < KIB * KIB {
        (KIB, "KiB")
    } else if bytes < KIB * KIB * KIB {
        (KIB * KIB, "MiB")
    } else {
        (KIB * KIB * KIB, "GiB")
    }
}

fn scaled(bytes: f64, divisor: f64, decimals: bool) -> String {
    if decimals {
        format!("{:.1}", bytes / divisor)
    } else {
        format!("{:.0}", bytes / divisor)
    }
}

/// `7.4 MiB`, `210 KiB`, `512 B`: one decimal below 100 of a unit.
pub fn amount(bytes: f64) -> String {
    let bytes = if bytes.is_finite() {
        bytes.max(0.0)
    } else {
        0.0
    };
    let (divisor, name) = unit(bytes);
    let decimals = divisor > 1.0 && bytes / divisor < 99.95;
    format!("{} {name}", scaled(bytes, divisor, decimals))
}

/// `4.5/7.4 MiB`: both figures in the total's unit.
pub fn fraction(sent: u64, total: u64) -> String {
    let (divisor, name) = unit(total as f64);
    let decimals = divisor > 1.0 && (total as f64) / divisor < 99.95;
    format!(
        "{}/{} {name}",
        scaled(sent.min(total) as f64, divisor, decimals),
        scaled(total as f64, divisor, decimals)
    )
}

pub fn rate(bytes_per_second: f64) -> String {
    format!("{}/s", amount(bytes_per_second))
}

/// `0:14`, `12:05`, `1:02:03`.
pub fn clock(seconds: f64) -> String {
    let seconds = if seconds.is_finite() {
        seconds.max(0.0) as u64
    } else {
        0
    };
    let (h, m, s) = (seconds / 3600, seconds / 60 % 60, seconds % 60);
    if h > 0 {
        format!("{h}:{m:02}:{s:02}")
    } else {
        format!("{m}:{s:02}")
    }
}

/// `3.2 s`, `35 s`, `2 min 5 s`, `1 h 2 min`.
pub fn span(seconds: f64) -> String {
    let seconds = if seconds.is_finite() {
        seconds.max(0.0)
    } else {
        0.0
    };
    if seconds < 9.95 {
        return format!("{seconds:.1} s");
    }
    let whole = seconds.round() as u64;
    if whole < 60 {
        format!("{whole} s")
    } else if whole < 3600 {
        format!("{} min {} s", whole / 60, whole % 60)
    } else {
        format!("{} h {} min", whole / 3600, whole / 60 % 60)
    }
}

/// Seconds left at this speed, rounded up; unknown without a speed.
pub fn eta(remaining: u64, bytes_per_second: f64) -> Option<u64> {
    if !bytes_per_second.is_finite() || bytes_per_second <= 0.0 {
        return None;
    }
    let seconds = (remaining as f64 / bytes_per_second).ceil();
    (seconds < 1e9).then_some(seconds as u64)
}

fn average(bytes: u64, seconds: f64) -> f64 {
    if seconds.is_finite() && seconds > 0.0 {
        bytes as f64 / seconds
    } else {
        0.0
    }
}

/// `Uploaded 7.4 MiB in 35 s (210 KiB/s)`.
pub fn done_summary(bytes: u64, seconds: f64) -> String {
    format!(
        "Uploaded {} in {} ({})",
        amount(bytes as f64),
        span(seconds),
        rate(average(bytes, seconds))
    )
}

/// The recent transfer rate: bytes gained over the last few seconds, so the
/// figure drops when the link slows instead of averaging the whole upload.
pub struct RateWindow {
    seconds: f64,
    samples: VecDeque<(f64, u64)>,
}

impl RateWindow {
    pub fn new(seconds: f64) -> Self {
        RateWindow {
            seconds,
            samples: VecDeque::new(),
        }
    }

    pub fn push(&mut self, time: f64, sent: u64) {
        if let Some(&(last_time, last_sent)) = self.samples.back() {
            // A clock that went backwards or a restarted count has no history.
            if time < last_time || sent < last_sent {
                self.samples.clear();
            } else if self.samples.len() >= 2 && time - self.samples[self.samples.len() - 2].0 < 0.1
            {
                // Samples stay a tenth of a second apart, so the history is
                // bounded however fast acknowledgements arrive.
                self.samples.pop_back();
            }
        }
        self.samples.push_back((time, sent));
        // Keep one sample at or before the window's start, so the window is
        // covered in full, and always the last two.
        while self.samples.len() > 2 && self.samples[1].0 <= time - self.seconds {
            self.samples.pop_front();
        }
    }

    /// Bytes per second at `now`, which may be later than the last sample.
    pub fn rate(&self, now: f64) -> f64 {
        let (Some(&(first_time, first_sent)), Some(&(last_time, last_sent))) =
            (self.samples.front(), self.samples.back())
        else {
            return 0.0;
        };
        let elapsed = now.max(last_time) - first_time;
        if elapsed <= 0.0 {
            return 0.0;
        }
        (last_sent - first_sent) as f64 / elapsed
    }
}

// ---- Writer: the worker ---------------------------------------------------

fn epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// What a finished upload leaves in state.json.
pub struct Totals {
    pub bytes: u64,
    pub seconds: f64,
}

impl Totals {
    pub fn bytes_per_second(&self) -> f64 {
        average(self.bytes, self.seconds)
    }
}

/// Receives "N bytes acknowledged, of T" from a transport and keeps the
/// workspace's progress file current. Recording never fails a transfer: a
/// progress file that cannot be written is only a missing display.
pub struct Recorder {
    dir: Option<PathBuf>,
    sent: u64,
    total: u64,
    started: Instant,
    advanced: Instant,
    uploaded: Option<Instant>,
    written: Option<Instant>,
    window: RateWindow,
}

impl Recorder {
    /// For requests whose progress nobody follows.
    pub fn none() -> Self {
        let now = Instant::now();
        Recorder {
            dir: None,
            sent: 0,
            total: 0,
            started: now,
            advanced: now,
            uploaded: None,
            written: None,
            window: RateWindow::new(WINDOW_SECONDS),
        }
    }

    /// Starts from zero, replacing whatever an earlier attempt left in `dir`.
    pub fn start(dir: &Path, total: u64) -> Self {
        let mut recorder = Recorder {
            dir: Some(dir.to_owned()),
            total,
            ..Self::none()
        };
        recorder.window.push(0.0, 0);
        recorder.write();
        // The first acknowledgement is written whenever it comes: a slow
        // second one must not leave the file saying nothing was sent.
        recorder.written = None;
        recorder
    }

    pub fn active(&self) -> bool {
        self.dir.is_some()
    }

    /// `sent` of `total` bytes have been acknowledged.
    pub fn advance(&mut self, sent: u64, total: u64) {
        if self.dir.is_none() || self.uploaded.is_some() {
            return;
        }
        let now = Instant::now();
        self.total = total;
        let sent = sent.min(total);
        if sent > self.sent {
            self.sent = sent;
            self.advanced = now;
        }
        self.window
            .push(now.duration_since(self.started).as_secs_f64(), self.sent);
        self.tick();
    }

    /// Every byte is on the destination, which now restores and launches.
    pub fn uploaded(&mut self) {
        if self.dir.is_none() || self.uploaded.is_some() {
            return;
        }
        self.sent = self.total;
        self.uploaded = Some(Instant::now());
        self.write();
    }

    /// A sign of life while nothing else changes; writes at most once a second.
    pub fn tick(&mut self) {
        if self.dir.is_some() && self.written.is_none_or(|at| at.elapsed() >= WRITE_INTERVAL) {
            self.write();
        }
    }

    /// The request is over, successfully or not: the live file goes, and a
    /// completed upload reports its totals.
    pub fn finish(self) -> Option<Totals> {
        clear(self.dir.as_deref()?);
        let seconds = self.uploaded?.duration_since(self.started).as_secs_f64();
        Some(Totals {
            bytes: self.total,
            seconds,
        })
    }

    fn write(&mut self) {
        let Some(dir) = &self.dir else {
            return;
        };
        let now = Instant::now();
        self.written = Some(now);
        // Other processes need wall-clock times. Deriving them from monotonic
        // ages keeps the intervals right when the wall clock is stepped.
        let wall = epoch();
        let at = |then: Instant| wall - now.duration_since(then).as_secs_f64();
        let elapsed = now.duration_since(self.started).as_secs_f64();
        let mut record = json!({
            "version": 1,
            "pid": std::process::id(),
            "stage": if self.uploaded.is_some() { "restoring" } else { "uploading" },
            "sent": self.sent,
            "total": self.total,
            "started_at": at(self.started),
            "advanced_at": at(self.advanced),
            "updated_at": wall,
            "bytes_per_second": self.window.rate(elapsed),
        });
        if let Some(done) = self.uploaded {
            record["uploaded_at"] = json!(at(done));
        }
        // A reader sees the previous file or this one, never part of either.
        let _ = (|| -> Result<()> {
            let mut file = NamedTempFile::new_in(dir)?;
            serde_json::to_writer(&mut file, &record)?;
            file.persist(dir.join(FILE))?;
            Ok(())
        })();
    }
}

/// Removes a workspace's live progress file, if any.
pub fn clear(dir: &Path) {
    let _ = fs::remove_file(dir.join(FILE));
}

// ---- Reader: status and follow --------------------------------------------

#[derive(Debug, PartialEq)]
pub struct Snapshot {
    pub restoring: bool,
    pub sent: u64,
    pub total: u64,
    pub started_at: f64,
    pub advanced_at: f64,
    pub updated_at: f64,
    pub uploaded_at: Option<f64>,
    pub bytes_per_second: f64,
    pub pid: Option<u64>,
}

/// A progress file's content, or None for anything that is not one. The file
/// is advisory, so garbage is ignored rather than reported.
pub fn parse(bytes: &[u8]) -> Option<Snapshot> {
    let v: Value = serde_json::from_slice(bytes).ok()?;
    let time = |key: &str| v[key].as_f64().filter(|t| t.is_finite() && *t >= 0.0);
    let restoring = match v["stage"].as_str()? {
        "uploading" => false,
        "restoring" => true,
        _ => return None,
    };
    let started_at = time("started_at")?;
    Some(Snapshot {
        restoring,
        sent: v["sent"].as_u64()?,
        total: v["total"].as_u64()?,
        started_at,
        advanced_at: time("advanced_at").unwrap_or(started_at),
        updated_at: time("updated_at").unwrap_or(started_at),
        uploaded_at: time("uploaded_at"),
        bytes_per_second: time("bytes_per_second").unwrap_or(0.0),
        pid: v["pid"].as_u64(),
    })
}

fn read(dir: &Path) -> Option<Snapshot> {
    let mut bytes = Vec::new();
    File::open(dir.join(FILE))
        .ok()?
        .take(64 * 1024)
        .read_to_end(&mut bytes)
        .ok()?;
    parse(&bytes)
}

/// Whether the process that wrote the file can still be running. Unknown counts
/// as running: the time since the last advance then decides.
fn running(pid: Option<u64>) -> bool {
    let Some(pid) = pid.and_then(|pid| libc::pid_t::try_from(pid).ok()) else {
        return true;
    };
    if pid <= 1 {
        return true;
    }
    let signalled = unsafe { libc::kill(pid, 0) } == 0;
    signalled || io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

/// What Status reports for a transfer in flight, as of `now`.
pub fn view(p: &Snapshot, now: f64, worker_running: bool, unicode: bool) -> Value {
    let total = p.total;
    let sent = if p.restoring {
        total
    } else {
        p.sent.min(total)
    };
    // A wall clock that went backwards must not produce negative times.
    let since = |then: f64| (now - then).max(0.0);
    let pct = if p.restoring {
        100
    } else {
        percent(sent, total)
    };
    let done = fraction(sent, total);
    if p.restoring {
        let uploaded_at = p.uploaded_at.unwrap_or(p.advanced_at);
        let seconds = (uploaded_at - p.started_at).max(0.0);
        let speed = average(total, seconds);
        let idle = since(p.updated_at);
        let stalled = !worker_running || idle > STALL_SECONDS;
        let mut v = json!({
            "stage": if stalled { "stalled" } else { "restoring" },
            "sent": sent, "total": total, "percent": pct,
            "bytes_per_second": speed, "eta_seconds": null,
            "elapsed_seconds": since(p.started_at), "upload_seconds": seconds,
        });
        let summary = if stalled {
            v["stalled_in"] = json!("restoring");
            v["stalled_seconds"] = json!(idle);
            v["worker_running"] = json!(worker_running);
            format!(
                "uploaded {} in {} ({}), then stalled: {} for {} while the destination was restoring and launching",
                amount(total as f64),
                span(seconds),
                rate(speed),
                if worker_running { "no sign of life from the worker" } else { "its worker stopped and nothing was heard" },
                clock(idle)
            )
        } else {
            format!(
                "upload done  {} in {} ({})  destination is restoring and launching  {}",
                amount(total as f64),
                span(seconds),
                rate(speed),
                clock(since(uploaded_at))
            )
        };
        v["summary"] = json!(summary);
        return v;
    }
    let idle = since(p.advanced_at);
    let stalled = !worker_running || idle > STALL_SECONDS;
    // The file is written when bytes are acknowledged, so its rate ages while
    // nothing arrives: spread it over the silence instead of repeating it.
    let speed = if stalled {
        0.0
    } else if idle > WINDOW_SECONDS {
        p.bytes_per_second * WINDOW_SECONDS / idle
    } else {
        p.bytes_per_second
    };
    let left = eta(total - sent, speed);
    let mut v = json!({
        "stage": if stalled { "stalled" } else { "uploading" },
        "sent": sent, "total": total, "percent": pct,
        "bytes_per_second": speed, "eta_seconds": left,
        "elapsed_seconds": since(p.started_at),
    });
    let summary = if stalled {
        v["stalled_in"] = json!("uploading");
        v["stalled_seconds"] = json!(idle);
        v["worker_running"] = json!(worker_running);
        format!(
            "upload stalled for {} at {pct}%  {done}  {}",
            clock(idle),
            if worker_running {
                "nothing acknowledged since"
            } else {
                "its worker is no longer running"
            }
        )
    } else {
        format!(
            "uploading  {} {pct}%  {done}  {}  ETA {}",
            bar(pct, 10, unicode),
            rate(speed),
            left.map_or("--:--".to_owned(), |s| clock(s as f64))
        )
    };
    v["summary"] = json!(summary);
    v
}

/// What Status reports for a finished transfer, from the totals in state.json.
fn finished(row: &Value) -> Option<Value> {
    let bytes = row["upload_bytes"].as_u64()?;
    let seconds = row["upload_seconds"]
        .as_f64()
        .filter(|s| s.is_finite() && *s >= 0.0)?;
    Some(json!({
        "stage": "done", "sent": bytes, "total": bytes, "percent": 100,
        "bytes_per_second": average(bytes, seconds), "eta_seconds": 0,
        "upload_seconds": seconds, "summary": done_summary(bytes, seconds),
    }))
}

/// Adds `upload` to a workspace's Status row: live figures while its snapshot
/// is in flight, the totals once it launched.
pub fn attach(row: &mut Value, dir: &Path) {
    let upload = if row["phase"] == "launched" {
        finished(row)
    } else if row["phase"] == "snapshotted" && row["error"].is_null() {
        read(dir).map(|p| view(&p, epoch(), running(p.pid), unicode_locale()))
    } else {
        None
    };
    if let Some(upload) = upload {
        row["upload"] = upload;
    }
}

// ---- Display: follow -------------------------------------------------------

/// Whether the terminal's locale can show the block characters of the bar.
pub fn unicode_locale() -> bool {
    utf8(["LC_ALL", "LC_CTYPE", "LANG"].map(|key| env::var(key).ok()))
}

/// POSIX precedence: the first of LC_ALL, LC_CTYPE and LANG that is set.
fn utf8(settings: [Option<String>; 3]) -> bool {
    settings
        .into_iter()
        .flatten()
        .find(|value| !value.is_empty())
        .is_some_and(|value| {
            let value = value.to_ascii_lowercase();
            value.contains("utf-8") || value.contains("utf8")
        })
}

fn columns() -> usize {
    let mut size: libc::winsize = unsafe { std::mem::zeroed() };
    if unsafe { libc::ioctl(libc::STDOUT_FILENO, libc::TIOCGWINSZ, &mut size) } == 0
        && size.ws_col > 0
    {
        size.ws_col as usize
    } else {
        80
    }
}

/// One line that fits the terminal, so redrawing it never wraps.
fn fit(text: &str, columns: usize) -> String {
    let limit = columns.saturating_sub(1).max(1);
    if text.chars().count() <= limit {
        return text.to_owned();
    }
    let mut cut: String = text.chars().take(limit.saturating_sub(1)).collect();
    cut.push(if unicode_locale() { '…' } else { '>' });
    cut
}

#[derive(Default)]
struct Shown {
    stage: String,
    percent: u64,
    sent: u64,
    at: Option<Instant>,
}

/// What a log gets instead of a redrawn line: a line when the stage changes,
/// every 10 % of progress, or after `quiet` seconds of slower progress.
fn log_due(shown: &Shown, stage: &str, percent: u64, sent: u64, quiet: f64) -> bool {
    if shown.stage != stage {
        return true;
    }
    let waited = shown.at.map_or(f64::MAX, |at| at.elapsed().as_secs_f64());
    match stage {
        "uploading" => percent >= shown.percent + 10 || (sent != shown.sent && waited >= quiet),
        "stalled" => waited >= 60.0,
        _ => false,
    }
}

/// Follow's output: permanent lines, plus the uploads in flight. On a terminal
/// those are one line redrawn in place; elsewhere they are occasional lines.
pub struct Display {
    tty: bool,
    live: bool,
    shown: HashMap<String, Shown>,
}

impl Display {
    pub fn new() -> Self {
        Display {
            tty: unsafe { libc::isatty(libc::STDOUT_FILENO) } == 1,
            live: false,
            shown: HashMap::new(),
        }
    }

    fn end_live(&mut self) {
        if self.live {
            // Return to the start of the redrawn line and erase it.
            print!("\r\x1b[K");
            self.live = false;
        }
    }

    /// A line that stays.
    pub fn line(&mut self, text: &str) {
        self.end_live();
        println!("{text}");
    }

    /// Shows every workspace of `rows` whose upload is in flight. Returns
    /// whether any is, so the caller can look again sooner.
    pub fn uploads(&mut self, rows: &[Value], batch: &str) -> bool {
        use std::io::Write;
        let mut live = Vec::new();
        for row in rows {
            let upload = &row["upload"];
            let Some(stage) = upload["stage"].as_str().filter(|stage| *stage != "done") else {
                continue;
            };
            let source = row["source"].as_str().unwrap_or("?");
            let label = if rows.len() > 1 {
                let name = Path::new(source)
                    .file_name()
                    .map_or(source.into(), |name| name.to_string_lossy());
                format!("{}: ", clean(&name))
            } else {
                String::new()
            };
            let summary = upload["summary"].as_str().unwrap_or(stage);
            let text = if stage == "stalled" {
                format!("{label}{summary}. If it stays stalled, `orca-offload retry {batch}` uploads again from zero.")
            } else {
                format!("{label}{summary}")
            };
            let percent = upload["percent"].as_u64().unwrap_or(0);
            let sent = upload["sent"].as_u64().unwrap_or(0);
            let shown = self.shown.entry(source.to_owned()).or_default();
            // The end of the upload stays on screen, whichever the output.
            let permanent = stage == "restoring" && shown.stage != stage;
            if permanent || (!self.tty && log_due(shown, stage, percent, sent, 10.0)) {
                *shown = Shown {
                    stage: stage.to_owned(),
                    percent,
                    sent,
                    at: Some(Instant::now()),
                };
                let text = if permanent {
                    format!("{label}upload done; the destination is restoring the workspace and launching the agent.")
                } else {
                    text
                };
                self.line(&text);
            } else if self.tty {
                shown.stage = stage.to_owned();
                live.push(text);
            }
        }
        if self.tty {
            if live.is_empty() {
                self.end_live();
            } else {
                print!("\r{}\x1b[K", fit(&live.join("  |  "), columns()));
                self.live = true;
            }
            let _ = io::stdout().flush();
        }
        rows.iter()
            .any(|row| matches!(row["upload"]["stage"].as_str(), Some(stage) if stage != "done"))
    }
}

impl Drop for Display {
    // An error printed after this must not continue the redrawn line.
    fn drop(&mut self) {
        use std::io::Write;
        self.end_live();
        let _ = io::stdout().flush();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bar_fills_in_proportion_at_any_width() {
        assert_eq!(bar(61, 10, true), "[██████░░░░]");
        assert_eq!(bar(61, 10, false), "[######----]");
        assert_eq!(bar(0, 10, false), "[----------]");
        assert_eq!(bar(99, 10, false), "[#########-]");
        assert_eq!(bar(100, 10, false), "[##########]");
        assert_eq!(bar(250, 4, false), "[####]");
        assert_eq!(
            bar(50, 20, false),
            format!("[{}{}]", "#".repeat(10), "-".repeat(10))
        );
        assert_eq!(bar(50, 0, false), "[]");
        assert_eq!(bar(33, 3, true).chars().count(), 5);
    }

    #[test]
    fn percent_rounds_down_and_survives_bad_totals() {
        assert_eq!(percent(0, 100), 0);
        assert_eq!(percent(61, 100), 61);
        assert_eq!(percent(999, 1000), 99);
        assert_eq!(percent(1000, 1000), 100);
        assert_eq!(percent(5, 0), 0);
        assert_eq!(percent(0, 0), 0);
        assert_eq!(percent(2000, 1000), 100);
        assert_eq!(percent(u64::MAX, u64::MAX), 100);
        assert_eq!(percent(u64::MAX / 2, u64::MAX), 49);
    }

    #[test]
    fn byte_units() {
        assert_eq!(amount(0.0), "0 B");
        assert_eq!(amount(512.0), "512 B");
        assert_eq!(amount(1024.0), "1.0 KiB");
        assert_eq!(amount(210.0 * 1024.0), "210 KiB");
        assert_eq!(amount(7.4 * 1024.0 * 1024.0), "7.4 MiB");
        assert_eq!(amount(512.0 * 1024.0 * 1024.0), "512 MiB");
        assert_eq!(amount(3.0 * 1024.0 * 1024.0 * 1024.0), "3.0 GiB");
        assert_eq!(amount(f64::NAN), "0 B");
        assert_eq!(amount(-5.0), "0 B");
        assert_eq!(rate(215040.0), "210 KiB/s");
        assert_eq!(fraction(4718592, 7759462), "4.5/7.4 MiB");
        assert_eq!(fraction(150 * 1024, 210 * 1024), "150/210 KiB");
        assert_eq!(fraction(10, 0), "0/0 B");
        assert_eq!(fraction(9 << 20, 7 << 20), "7.0/7.0 MiB");
    }

    #[test]
    fn times() {
        assert_eq!(clock(14.0), "0:14");
        assert_eq!(clock(14.9), "0:14");
        assert_eq!(clock(725.0), "12:05");
        assert_eq!(clock(3723.0), "1:02:03");
        assert_eq!(clock(-3.0), "0:00");
        assert_eq!(clock(f64::INFINITY), "0:00");
        assert_eq!(span(3.21), "3.2 s");
        assert_eq!(span(35.2), "35 s");
        assert_eq!(span(125.0), "2 min 5 s");
        assert_eq!(span(3725.0), "1 h 2 min");
        assert_eq!(span(-1.0), "0.0 s");
        assert_eq!(
            done_summary(7759462, 35.24),
            "Uploaded 7.4 MiB in 35 s (215 KiB/s)"
        );
        assert_eq!(done_summary(100, 0.0), "Uploaded 100 B in 0.0 s (0 B/s)");
    }

    #[test]
    fn eta_rounds_up_and_is_unknown_without_speed() {
        assert_eq!(eta(2900 * 1024, 210.0 * 1024.0), Some(14));
        assert_eq!(eta(0, 100.0), Some(0));
        assert_eq!(eta(1, 100.0), Some(1));
        assert_eq!(eta(100, 0.0), None);
        assert_eq!(eta(100, -5.0), None);
        assert_eq!(eta(100, f64::NAN), None);
        assert_eq!(eta(u64::MAX, 1e-9), None);
    }

    #[test]
    fn rate_follows_the_recent_window_not_the_whole_upload() {
        let mut window = RateWindow::new(5.0);
        assert_eq!(window.rate(0.0), 0.0);
        window.push(0.0, 0);
        assert_eq!(window.rate(0.0), 0.0);
        // Twenty seconds at 1000 B/s.
        for second in 1..=20 {
            window.push(second as f64, second * 1000);
        }
        assert_eq!(window.rate(20.0), 1000.0);
        // The link slows to 100 B/s: after one window the rate is the new one,
        // where the average since the start would still say about 800.
        for second in 21..=25 {
            window.push(second as f64, 20_000 + (second - 20) * 100);
        }
        assert_eq!(window.rate(25.0), 100.0);
        // Nothing arrives: the rate decays with the silence.
        assert_eq!(window.rate(30.0), 50.0);
        assert!(window.samples.len() <= 7);
    }

    #[test]
    fn rate_window_guards() {
        let mut window = RateWindow::new(5.0);
        // Bursts of acknowledgements do not grow the history without bound.
        for n in 0..10_000u64 {
            window.push(n as f64 / 1000.0, n);
        }
        assert!(window.samples.len() <= 60, "{}", window.samples.len());
        assert!((window.rate(9.999) - 1000.0).abs() < 1.0);
        // A clock going backwards or a restarted count drops the history.
        window.push(3.0, 20_000);
        assert_eq!(window.samples.len(), 1);
        assert_eq!(window.rate(3.0), 0.0);
        window.push(4.0, 5);
        assert_eq!(window.samples.len(), 1);
        // Two samples at the same instant are not a division by zero.
        window.push(4.0, 50);
        assert_eq!(window.rate(4.0), 0.0);
        // Chunks slower than the window still give a rate from the last two.
        let mut slow = RateWindow::new(5.0);
        slow.push(0.0, 0);
        slow.push(20.0, 1000);
        slow.push(40.0, 2000);
        assert_eq!(slow.rate(40.0), 50.0);
    }

    fn snapshot(sent: u64, total: u64) -> Snapshot {
        Snapshot {
            restoring: false,
            sent,
            total,
            started_at: 1000.0,
            advanced_at: 1021.0,
            updated_at: 1021.0,
            uploaded_at: None,
            bytes_per_second: 215040.0,
            pid: None,
        }
    }

    #[test]
    fn live_view_reports_numbers_and_the_line() {
        let v = view(&snapshot(4718592, 7759462), 1021.5, true, true);
        assert_eq!(v["stage"], "uploading");
        assert_eq!(v["sent"], 4718592);
        assert_eq!(v["total"], 7759462);
        assert_eq!(v["percent"], 60);
        assert_eq!(v["bytes_per_second"], 215040.0);
        assert_eq!(v["eta_seconds"], 15);
        assert_eq!(v["elapsed_seconds"], 21.5);
        assert_eq!(
            v["summary"],
            "uploading  [██████░░░░] 60%  4.5/7.4 MiB  210 KiB/s  ETA 0:15"
        );
        let ascii = view(&snapshot(4718592, 7759462), 1021.5, true, false);
        assert_eq!(
            ascii["summary"],
            "uploading  [######----] 60%  4.5/7.4 MiB  210 KiB/s  ETA 0:15"
        );
    }

    #[test]
    fn view_guards_zero_totals_overshoot_and_clocks() {
        // total = 0
        let v = view(&snapshot(0, 0), 1021.0, true, false);
        assert_eq!(
            (&v["percent"], &v["sent"], &v["eta_seconds"]),
            (&json!(0), &json!(0), &json!(0))
        );
        // sent > total
        let v = view(&snapshot(900, 500), 1021.0, true, false);
        assert_eq!(
            (&v["sent"], &v["percent"], &v["eta_seconds"]),
            (&json!(500), &json!(100), &json!(0))
        );
        // The wall clock went backwards: no negative times, not stalled.
        let v = view(&snapshot(100, 500), 900.0, true, false);
        assert_eq!(v["stage"], "uploading");
        assert_eq!(v["elapsed_seconds"], 0.0);
        // No speed yet: the ETA is unknown, not zero or infinite.
        let mut fresh = snapshot(0, 500);
        fresh.bytes_per_second = 0.0;
        let v = view(&fresh, 1021.0, true, false);
        assert!(v["eta_seconds"].is_null());
        assert!(v["summary"].as_str().unwrap().ends_with("ETA --:--"));
        // The recorded rate ages while nothing is acknowledged.
        let v = view(&snapshot(100, 500), 1031.0, true, false);
        assert_eq!(v["stage"], "uploading");
        assert_eq!(v["bytes_per_second"], 107520.0);
    }

    #[test]
    fn a_dead_or_silent_upload_is_stalled_not_moving() {
        // Silent for longer than the limit.
        let v = view(&snapshot(4718592, 7759462), 1021.0 + 45.0, true, true);
        assert_eq!(v["stage"], "stalled");
        assert_eq!(v["stalled_in"], "uploading");
        assert_eq!(v["stalled_seconds"], 45.0);
        assert_eq!(v["bytes_per_second"], 0.0);
        assert!(v["eta_seconds"].is_null());
        assert_eq!(
            v["summary"],
            "upload stalled for 0:45 at 60%  4.5/7.4 MiB  nothing acknowledged since"
        );
        assert!(!v["summary"].as_str().unwrap().contains('█'));
        // Its worker is gone: stalled at once, whatever the clock says.
        let v = view(&snapshot(4718592, 7759462), 1023.0, false, true);
        assert_eq!(v["stage"], "stalled");
        assert_eq!(v["worker_running"], false);
        assert!(v["summary"].as_str().unwrap().contains("no longer running"));
        // Just under the limit is still an upload.
        let v = view(&snapshot(1, 2), 1021.0 + STALL_SECONDS - 1.0, true, true);
        assert_eq!(v["stage"], "uploading");
    }

    #[test]
    fn restoring_reports_the_finished_upload() {
        let mut p = snapshot(7759462, 7759462);
        p.restoring = true;
        p.uploaded_at = Some(1035.0);
        p.updated_at = 1046.5;
        let v = view(&p, 1047.0, true, true);
        assert_eq!(v["stage"], "restoring");
        assert_eq!(v["percent"], 100);
        assert_eq!(v["upload_seconds"], 35.0);
        assert!(v["eta_seconds"].is_null());
        assert_eq!(
            v["summary"],
            "upload done  7.4 MiB in 35 s (217 KiB/s)  destination is restoring and launching  0:12"
        );
        // No heartbeat from the worker while the destination restores.
        let v = view(&p, 1046.5 + 90.0, true, true);
        assert_eq!(v["stage"], "stalled");
        assert_eq!(v["stalled_in"], "restoring");
        assert_eq!(v["stalled_seconds"], 90.0);
        // A restoring record with a short count still reports the whole upload.
        p.sent = 5;
        assert_eq!(view(&p, 1047.0, true, true)["sent"], 7759462);
    }

    #[test]
    fn only_a_progress_record_parses() {
        let good = br#"{"version":1,"pid":4242,"stage":"uploading","sent":10,"total":20,
            "started_at":1000.5,"advanced_at":1001.5,"updated_at":1002.5,"bytes_per_second":7.5}"#;
        let p = parse(good).unwrap();
        assert_eq!(
            (p.sent, p.total, p.pid, p.restoring),
            (10, 20, Some(4242), false)
        );
        assert_eq!(
            (p.started_at, p.advanced_at, p.updated_at),
            (1000.5, 1001.5, 1002.5)
        );
        for bad in [
            &b""[..],
            b"\0\0\0\0",
            b"not json",
            b"[]",
            b"{}",
            b"null",
            br#"{"stage":"uploading","sent":10,"total":20"#,
            br#"{"stage":"uploading","sent":-1,"total":20,"started_at":1}"#,
            br#"{"stage":"uploading","sent":"10","total":20,"started_at":1}"#,
            br#"{"stage":"uploading","sent":1.5,"total":20,"started_at":1}"#,
            br#"{"stage":"flying","sent":10,"total":20,"started_at":1}"#,
            br#"{"stage":"uploading","sent":10,"total":20}"#,
            br#"{"stage":"uploading","sent":10,"total":20,"started_at":-4}"#,
            br#"{"stage":"uploading","sent":10,"total":20,"started_at":"now"}"#,
        ] {
            assert_eq!(parse(bad), None, "{}", String::from_utf8_lossy(bad));
        }
        // Optional fields fall back instead of rejecting the record.
        let sparse = parse(br#"{"stage":"restoring","sent":1,"total":2,"started_at":7}"#).unwrap();
        assert_eq!(
            (sparse.advanced_at, sparse.updated_at, sparse.pid),
            (7.0, 7.0, None)
        );
        assert!(sparse.restoring);
    }

    #[test]
    fn recorder_writes_whole_files_and_reports_totals() {
        let dir = tempdir().unwrap();
        let file = dir.path().join(FILE);
        fs::write(&file, b"left by a dead worker").unwrap();
        let mut recorder = Recorder::start(dir.path(), 1000);
        let first = read(dir.path()).unwrap();
        assert_eq!((first.sent, first.total, first.restoring), (0, 1000, false));
        assert_eq!(first.pid, Some(std::process::id() as u64));
        // Within the same second nothing is rewritten, however many chunks.
        recorder.advance(100, 1000);
        assert_eq!(read(dir.path()).unwrap().sent, 100);
        recorder.advance(400, 1000);
        recorder.advance(5000, 1000);
        assert_eq!(read(dir.path()).unwrap().sent, 100);
        assert_eq!(recorder.sent, 1000);
        // A stage change is written at once.
        recorder.uploaded();
        let done = read(dir.path()).unwrap();
        assert!(done.restoring && done.sent == 1000 && done.uploaded_at.is_some());
        recorder.advance(3, 1000);
        assert_eq!(recorder.sent, 1000);
        // No temporary file is left beside it.
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        let totals = recorder.finish().unwrap();
        assert_eq!(totals.bytes, 1000);
        assert!(totals.seconds >= 0.0 && totals.bytes_per_second() >= 0.0);
        assert!(!file.exists());
        // An upload that never completed has no totals, and leaves no file.
        let recorder = Recorder::start(dir.path(), 1000);
        assert!(recorder.finish().is_none());
        assert!(!file.exists());
        // Nobody listening: nothing is written anywhere.
        let mut silent = Recorder::none();
        silent.advance(1, 2);
        silent.uploaded();
        silent.tick();
        assert!(!silent.active() && silent.finish().is_none());
        // A directory that is gone loses the display, not the transfer.
        let gone = dir.path().join("missing");
        let mut lost = Recorder::start(&gone, 10);
        lost.advance(10, 10);
        lost.uploaded();
        assert_eq!(lost.finish().unwrap().bytes, 10);
    }

    #[test]
    fn status_rows_gain_an_upload_only_when_one_is_known() {
        let dir = tempdir().unwrap();
        let mut row = json!({"phase":"snapshotted"});
        attach(&mut row, dir.path());
        assert!(row.get("upload").is_none(), "no file");
        for garbage in [&b""[..], b"\xff\xfe garbage", b"{\"stage\":"] {
            fs::write(dir.path().join(FILE), garbage).unwrap();
            attach(&mut row, dir.path());
            assert!(row.get("upload").is_none(), "{garbage:?}");
        }
        let mut recorder = Recorder::start(dir.path(), 1000);
        attach(&mut row, dir.path());
        assert_eq!(row["upload"]["stage"], "uploading");
        assert_eq!(row["upload"]["total"], 1000);
        // Another phase, or a recorded error, is not an upload in flight.
        for other in [
            json!({"phase":"checkpointed"}),
            json!({"phase":"snapshotted","error":"x"}),
        ] {
            let mut row = other;
            attach(&mut row, dir.path());
            assert!(row.get("upload").is_none());
        }
        recorder.uploaded();
        let totals = recorder.finish().unwrap();
        let mut row = json!({"phase":"launched","upload_bytes":7759462u64,"upload_seconds":35.24,
            "upload_bytes_per_second":1.0});
        attach(&mut row, dir.path());
        assert_eq!(row["upload"]["stage"], "done");
        assert_eq!(
            row["upload"]["summary"],
            "Uploaded 7.4 MiB in 35 s (215 KiB/s)"
        );
        assert_eq!(row["upload"]["sent"], 7759462u64);
        assert!(totals.seconds < 5.0);
        // A batch launched by an older helper has no totals to show.
        let mut old = json!({"phase":"launched"});
        attach(&mut old, dir.path());
        assert!(old.get("upload").is_none());
    }

    #[test]
    fn a_vanished_writer_is_not_running() {
        assert!(running(None));
        assert!(running(Some(0)));
        assert!(running(Some(1)));
        assert!(running(Some(std::process::id() as u64)));
        assert!(running(Some(u64::MAX)));
        let mut child = Command::new("true").spawn().unwrap();
        let pid = child.id() as u64;
        child.wait().unwrap();
        assert!(!running(Some(pid)));
    }

    #[test]
    fn locale_decides_the_bar_characters() {
        let set = |a: &str, b: &str, c: &str| {
            utf8([a, b, c].map(|v| (!v.is_empty()).then(|| v.to_owned())))
        };
        assert!(set("", "", "en_US.UTF-8"));
        assert!(set("", "", "pt_PT.utf8"));
        assert!(!set("", "", "C"));
        assert!(!set("", "", ""));
        assert!(!set("C", "", "en_US.UTF-8"), "LC_ALL wins");
        assert!(set("", "C.UTF-8", "C"), "LC_CTYPE before LANG");
        assert!(!set("POSIX", "en_US.UTF-8", "en_US.UTF-8"));
    }

    #[test]
    fn logs_get_a_line_per_ten_percent_or_quiet_interval() {
        let shown = |stage: &str, percent, sent, ago: u64| Shown {
            stage: stage.to_owned(),
            percent,
            sent,
            at: Some(Instant::now() - Duration::from_secs(ago)),
        };
        // The first sight of a stage is always a line.
        assert!(log_due(&Shown::default(), "uploading", 0, 0, 10.0));
        assert!(log_due(
            &shown("uploading", 90, 9, 0),
            "restoring",
            100,
            10,
            10.0
        ));
        // Then every 10 %...
        assert!(!log_due(
            &shown("uploading", 20, 2, 1),
            "uploading",
            29,
            3,
            10.0
        ));
        assert!(log_due(
            &shown("uploading", 20, 2, 1),
            "uploading",
            30,
            3,
            10.0
        ));
        // ...or after the quiet interval when it moved at all.
        assert!(log_due(
            &shown("uploading", 20, 2, 11),
            "uploading",
            21,
            3,
            10.0
        ));
        assert!(!log_due(
            &shown("uploading", 20, 2, 11),
            "uploading",
            20,
            2,
            10.0
        ));
        // A stalled upload repeats once a minute; restoring is said once.
        assert!(!log_due(
            &shown("stalled", 20, 2, 30),
            "stalled",
            20,
            2,
            10.0
        ));
        assert!(log_due(
            &shown("stalled", 20, 2, 61),
            "stalled",
            20,
            2,
            10.0
        ));
        assert!(!log_due(
            &shown("restoring", 100, 2, 600),
            "restoring",
            100,
            2,
            10.0
        ));
    }

    #[test]
    fn a_redrawn_line_never_wraps() {
        assert_eq!(fit("short", 80), "short");
        assert_eq!(fit(&"x".repeat(200), 80).chars().count(), 79);
        assert_eq!(fit("anything", 0).chars().count(), 1);
    }
}
