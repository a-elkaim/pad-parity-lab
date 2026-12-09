//! DualSense output capture (`LARP_PADCAP=1`), in the file format of the PS5
//! capture payload `padcap` (pad-parity-lab `ps5/padcap`),
//! so the two can be decoded and compared with the same tools.
//!
//! Two levels are recorded:
//!
//! - What the title hands over, at the points the PS5 build hands the same
//!   things to the system: the `PadHaptics` group (2 channels) and the `Pad`
//!   group (the speaker; its left channel, the PS5's is mono), 256 frames
//!   per mixer frame, before our gain; the trigger effects rebuilt as the
//!   `ScePadTriggerEffectParam` the PS5 build fills (`0x1685c30`: it copies
//!   each mode's parameter bytes over the previous ones and keeps the rest,
//!   and an "off" keeps all of them); `SetRumble`'s motors as the PS5 build's
//!   `scePadSetVibration` bytes (`0x8412ff8`: level x 65535, then
//!   `x * 0xff01 >> 24`); the light bar.
//! - What reaches the pad: each buffer the haptics player gives WASAPI
//!   (channels 3 and 4, the actuators, and 1 and 2, the speaker, after gain
//!   and clamping), and each HID output report we write.
//!
//! With `LARP_PADCAP=1` the capture is armed but idle: the web app
//! (`padcap_web.py`) starts and stops it through `larpcap.ctl` in
//! `LARP_PADCAP_DIR` (or `logs` beside the `bin` folder of the executable),
//! one line `<seq> start <name>` or `<seq> stop`; each start opens a new
//! `<name>.bin`, each stop closes it. larp answers in `larpcap.state`
//! (`<seq> <unix seconds> idle|capturing <name>|error <text>`), rewritten
//! every second, so the app also knows whether larp runs. A command already
//! in the file when larp starts is not acted on. While idle the hooks cost
//! one atomic load. Records go through a bounded channel to a writer thread
//! (a full channel drops the record and counts it).

use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, SyncSender, TrySendError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub(crate) const R_VIB: u16 = 1;
pub(crate) const R_TRIG: u16 = 2;
pub(crate) const R_LIGHT: u16 = 3;
pub(crate) const R_LRESET: u16 = 4;
pub(crate) const R_AUDIO: u16 = 5;
pub(crate) const R_HID: u16 = 6;
/// A voice sent to `PadHaptics` (as the PS5 payload's `R_SEND`): extra = category index,
/// a0 = voice, a1 = 0; body: level sent, 4 pan gains, voice level (f32 bits), route, 0.
pub(crate) const R_SEND: u16 = 7;
const R_SYNC: u16 = 100;
const R_TEXT: u16 = 101;
const R_PCTIME: u16 = 200;

/// Audio kinds (the PS5 capture has 1 and 2).
pub(crate) const K_SPEAKER: u16 = 1;
pub(crate) const K_HAPTICS: u16 = 2;
pub(crate) const K_HAPTICS_SENT: u16 = 3;
pub(crate) const K_SPEAKER_SENT: u16 = 4;

const HEADER: usize = 40;
const QUEUE: usize = 8192;

struct Capture {
    tx: SyncSender<Vec<u8>>,
    start: Instant,
}

static CAPTURE: LazyLock<Option<Capture>> = LazyLock::new(open);
static ACTIVE: AtomicBool = AtomicBool::new(false);
static DROPPED: AtomicU64 = AtomicU64::new(0);
static TRIGGERS: Mutex<TriggerState> = Mutex::new(TriggerState::new());

fn enabled_from(raw: Option<&str>) -> bool {
    matches!(raw.map(str::trim), Some("1" | "true" | "on" | "yes"))
}

/// Whether a capture file is open (the web app starts and stops it).
pub(crate) fn on() -> bool {
    ACTIVE.load(Ordering::Relaxed)
}

fn open() -> Option<Capture> {
    if !enabled_from(std::env::var("LARP_PADCAP").ok().as_deref()) {
        return None;
    }
    let dir = std::env::var_os("LARP_PADCAP_DIR")
        .map(PathBuf::from)
        .or_else(|| {
            let exe = std::env::current_exe().ok()?;
            Some(exe.parent()?.parent()?.join("logs"))
        })?;
    if let Err(e) = std::fs::create_dir_all(&dir) {
        tracing::warn!(dir = %dir.display(), "padcap: cannot make the folder: {e}");
        return None;
    }
    let (tx, rx) = std::sync::mpsc::sync_channel(QUEUE);
    let start = Instant::now();
    let folder = dir.clone();
    let spawned = std::thread::Builder::new()
        .name("padcap writer".into())
        .spawn(move || write_loop(&folder, rx, start));
    if let Err(e) = spawned {
        tracing::warn!("padcap: cannot start the writer: {e}");
        return None;
    }
    tracing::info!(dir = %dir.display(), "padcap: armed; start and stop it from the padcap web app");
    Some(Capture { tx, start })
}

/// Arms the capture if it is asked for (the writer then waits for commands).
pub(crate) fn init() {
    let _ = CAPTURE.is_some();
}

#[derive(Debug, PartialEq, Eq)]
enum Command {
    Start(String),
    Stop,
}

/// `<seq> start <name>` or `<seq> stop`; names (`<time>-larpcap[-<name>]`)
/// hold `larpcap` and only letters, digits, `-` and `_` (no paths).
fn parse_command(text: &str) -> Option<(u64, Command)> {
    let mut words = text.split_whitespace();
    let seq = words.next()?.parse().ok()?;
    let command = match (words.next()?, words.next()) {
        ("start", Some(name)) if valid_name(name) => Command::Start(name.to_owned()),
        ("stop", None) => Command::Stop,
        _ => return None,
    };
    if words.next().is_some() {
        return None;
    }
    Some((seq, command))
}

fn valid_name(name: &str) -> bool {
    name.len() <= 96
        && name.contains("larpcap")
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn read_command(path: &Path) -> Option<(u64, Command)> {
    parse_command(&std::fs::read_to_string(path).ok()?)
}

fn unix_nanos() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_nanos() as u64)
}

fn write_state(path: &Path, seq: u64, state: &str) {
    let tmp = path.with_extension("state.tmp");
    let line = format!("{seq} {} {state}\n", unix_nanos() / 1_000_000_000);
    if std::fs::write(&tmp, line).is_ok() {
        let _ = std::fs::rename(&tmp, path);
    }
}

struct Open {
    out: std::io::BufWriter<std::fs::File>,
    name: String,
}

fn start_file(dir: &Path, name: &str, start: Instant) -> std::io::Result<Open> {
    use std::io::Write;
    let path = dir.join(format!("{name}.bin"));
    let file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&path)?;
    let mut out = std::io::BufWriter::with_capacity(1 << 20, file);
    out.write_all(b"PADCAP1\0")?;
    out.write_all(&1_000_000_000u64.to_le_bytes())?; // clock: ns
    out.write_all(&0u64.to_le_bytes())?;
    out.write_all(&0u64.to_le_bytes())?;
    let now = start.elapsed().as_nanos() as u64;
    let text = format!("larp padcap 2: {}", path.display());
    out.write_all(&record(R_TEXT, 0, now, 0, 0, &[text.as_bytes(), &[0]]))?;
    // The triggers as the pad has them now, set before the capture started.
    let current = TRIGGERS
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .current();
    if let Some(param) = current {
        out.write_all(&record(R_TRIG, 0, now, 0, 0, &[&param]))?;
    }
    Ok(Open {
        out,
        name: name.to_owned(),
    })
}

fn write_loop(dir: &Path, rx: Receiver<Vec<u8>>, start: Instant) {
    use std::io::Write;
    let ctl = dir.join("larpcap.ctl");
    let state_path = dir.join("larpcap.state");
    // A command left from an earlier run is not acted on.
    let mut seq = read_command(&ctl).map_or(0, |(s, _)| s);
    let mut open: Option<Open> = None;
    let mut state = String::from("idle");
    let mut last_sync = Instant::now();
    let mut last_state = Instant::now() - Duration::from_secs(2);
    let mut last_poll = Instant::now();
    loop {
        match rx.recv_timeout(Duration::from_millis(100)) {
            Ok(rec) => {
                if let Some(o) = open.as_mut() {
                    if let Err(e) = o.out.write_all(&rec) {
                        ACTIVE.store(false, Ordering::Relaxed);
                        state = format!("error writing {}: {e}", o.name);
                        open = None;
                        last_state = Instant::now() - Duration::from_secs(2);
                    }
                }
            }
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
        }
        if last_poll.elapsed() >= Duration::from_millis(100) {
            last_poll = Instant::now();
            if let Some((s, command)) = read_command(&ctl) {
                if s > seq {
                    seq = s;
                    ACTIVE.store(false, Ordering::Relaxed);
                    if let Some(mut o) = open.take() {
                        let _ = o.out.flush();
                        tracing::info!(name = %o.name, "padcap: capture stopped");
                    }
                    state = String::from("idle");
                    if let Command::Start(name) = command {
                        match start_file(dir, &name, start) {
                            Ok(o) => {
                                tracing::info!(name = %name, "padcap: capturing the DualSense output");
                                state = format!("capturing {name}");
                                open = Some(o);
                                last_sync = Instant::now() - Duration::from_secs(2);
                                ACTIVE.store(true, Ordering::Relaxed);
                            }
                            Err(e) => state = format!("error starting {name}: {e}"),
                        }
                    }
                    last_state = Instant::now() - Duration::from_secs(2);
                }
            }
        }
        if let Some(o) = open.as_mut() {
            if last_sync.elapsed() >= Duration::from_secs(1) {
                last_sync = Instant::now();
                let now = start.elapsed().as_nanos() as u64;
                let unix = unix_nanos();
                let dropped = DROPPED.load(Ordering::Relaxed);
                let _ = o.out.write_all(&record(
                    R_SYNC,
                    0,
                    now,
                    now,
                    unix,
                    &[&dropped.to_le_bytes()],
                ));
                let _ = o.out.write_all(&record(R_PCTIME, 0, now, now, unix, &[]));
                let _ = o.out.flush();
            }
        }
        if last_state.elapsed() >= Duration::from_secs(1) {
            last_state = Instant::now();
            write_state(&state_path, seq, &state);
        }
    }
    if let Some(mut o) = open {
        let _ = o.out.flush();
    }
}

/// One record: the PS5 payload's header (stamp, len, type, extra, time, a0,
/// a1), then the body parts, padded to a multiple of 8.
pub(crate) fn record(ty: u16, extra: u16, time: u64, a0: u64, a1: u64, body: &[&[u8]]) -> Vec<u8> {
    let n: usize = body.iter().map(|b| b.len()).sum();
    let len = (HEADER + n + 7) & !7;
    let mut r = Vec::with_capacity(len);
    r.extend_from_slice(&0u64.to_le_bytes());
    r.extend_from_slice(&(len as u32).to_le_bytes());
    r.extend_from_slice(&ty.to_le_bytes());
    r.extend_from_slice(&extra.to_le_bytes());
    r.extend_from_slice(&time.to_le_bytes());
    r.extend_from_slice(&a0.to_le_bytes());
    r.extend_from_slice(&a1.to_le_bytes());
    for b in body {
        r.extend_from_slice(b);
    }
    r.resize(len, 0);
    r
}

fn send(ty: u16, extra: u16, a0: u64, a1: u64, body: &[&[u8]]) {
    let Some(c) = CAPTURE.as_ref() else { return };
    if !on() {
        return;
    }
    let time = c.start.elapsed().as_nanos() as u64;
    match c.tx.try_send(record(ty, extra, time, a0, a1, body)) {
        Ok(()) => {}
        Err(TrySendError::Full(_) | TrySendError::Disconnected(_)) => {
            DROPPED.fetch_add(1, Ordering::Relaxed);
        }
    }
}

fn floats(samples: impl Iterator<Item = f32>, n: usize) -> Vec<u8> {
    let mut b = Vec::with_capacity(n * 4);
    for s in samples {
        b.extend_from_slice(&s.to_le_bytes());
    }
    b
}

/// A mixer frame of the `PadHaptics` group (stereo, interleaved as the PS5's
/// haptics port gets it) or of the `Pad` group (its left channel: mono, as
/// the PS5's speaker port).
pub(crate) fn group_frame(kind: u16, left: &[f32], right: &[f32]) {
    if !on() {
        return;
    }
    let pcm = if kind == K_HAPTICS {
        floats(
            left.iter().zip(right).flat_map(|(&l, &r)| [l, r]),
            left.len() * 2,
        )
    } else {
        floats(left.iter().copied(), left.len())
    };
    send(R_AUDIO, kind, 0, left.len() as u64, &[&pcm]);
}

/// A buffer the haptics player hands WASAPI: `out` interleaved, `channels`
/// channels, `frames` frames. Records channels 3-4 and 1-2 (stereo each).
pub(crate) fn sent(out: &[f32], channels: usize, frames: usize) {
    if !on() || channels < 4 {
        return;
    }
    let frames = frames.min(out.len() / channels);
    for (kind, first) in [(K_HAPTICS_SENT, 2), (K_SPEAKER_SENT, 0)] {
        let pcm = floats(
            out.chunks_exact(channels)
                .take(frames)
                .flat_map(|f| [f[first], f[first + 1]]),
            frames * 2,
        );
        send(R_AUDIO, kind, 0, frames as u64, &[&pcm]);
    }
}

/// A voice sent to `PadHaptics`: its category, route, level and pan gains.
pub(crate) fn pad_send(category: i16, voice: usize, route: u32, level: f32, gains: [f32; 4]) {
    if on() {
        let mut b = [0u8; 32];
        let words = [
            level.to_bits(),
            gains[0].to_bits(),
            gains[1].to_bits(),
            gains[2].to_bits(),
            gains[3].to_bits(),
            level.to_bits(),
            route,
            0,
        ];
        for (chunk, w) in b.chunks_exact_mut(4).zip(words) {
            chunk.copy_from_slice(&w.to_le_bytes());
        }
        send(R_SEND, category as u16, voice as u64, 0, &[&b]);
    }
}

/// An HID output report as written to the pad.
pub(crate) fn hid(report: &[u8]) {
    if on() {
        send(R_HID, 0, 0, report.len() as u64, &[report]);
    }
}

/// The PS5 build's motor byte (`0x8412ff8`) for a level.
pub(crate) fn motor_byte(level: f32) -> u8 {
    let scaled = (level.clamp(0.0, 1.0) * 65535.0) as u64;
    ((scaled * 0xff01) >> 24) as u8
}

/// `SetRumble` from the title: recorded as the PS5's `scePadSetVibration`
/// bytes (large = low-frequency motor). a1 holds the two levels' f32 bits.
pub(crate) fn rumble(pad: usize, low: f32, high: f32) {
    if !on() {
        return;
    }
    let bits = u64::from(low.to_bits()) | u64::from(high.to_bits()) << 32;
    send(
        R_VIB,
        0,
        pad as u64,
        bits,
        &[&[motor_byte(low), motor_byte(high)]],
    );
}

/// A trigger or light-bar effect object the title applied (`kind`, `target`
/// and its value bytes, as `playstation::capture` reads them).
///
/// The trigger state is kept even while no capture runs (when the armed
/// capture exists), so a capture started later records the triggers as the
/// pad has them: each new file starts with that state (see `start_file`).
pub(crate) fn effect(kind: i32, target: u32, values: &[u8; 16]) {
    if CAPTURE.is_none() {
        return;
    }
    match (target, kind) {
        (4, 1) if on() => send(R_LIGHT, 0, 0, 0, &[&[values[0], values[1], values[2], 0]]),
        (4, 2) if on() => send(R_LRESET, 0, 0, 0, &[]),
        (2 | 3, _) => {
            let param = TRIGGERS
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .apply(kind, target, values);
            if let Some(param) = param {
                if on() {
                    send(R_TRIG, 0, 0, 0, &[&param]);
                }
            }
        }
        _ => {}
    }
}

/// Sony mode and parameter byte count for an effect kind, as the PS5 build's
/// apply (`0x1685c30`) maps them; `None` for kinds it ignores.
pub(crate) fn sony_mode(kind: i32) -> Option<(u32, usize)> {
    match kind {
        2 => Some((0, 0)),
        3 => Some((1, 2)),
        4 => Some((2, 3)),
        5 => Some((3, 3)),
        7 => Some((4, 10)),
        8 => Some((5, 4)),
        9 => Some((6, 11)),
        _ => None,
    }
}

/// The two trigger commands the PS5 build keeps in its pad object (L2 then
/// R2: u32 mode, u32 padding, 48 parameter bytes each).
pub(crate) struct TriggerState {
    commands: [(u32, [u8; 48]); 2],
    last: Option<[u8; 0x78]>,
}

impl TriggerState {
    pub(crate) const fn new() -> Self {
        Self {
            commands: [(0, [0; 48]); 2],
            last: None,
        }
    }

    /// Applies an effect; returns the `ScePadTriggerEffectParam` when it
    /// differs from the last one returned.
    pub(crate) fn apply(
        &mut self,
        kind: i32,
        target: u32,
        values: &[u8; 16],
    ) -> Option<[u8; 0x78]> {
        let index = match target {
            2 => 0,
            3 => 1,
            _ => return None,
        };
        let (mode, n) = sony_mode(kind)?;
        let command = &mut self.commands[index];
        command.0 = mode;
        command.1[..n].copy_from_slice(&values[..n]);
        let param = self.param();
        if self.last == Some(param) {
            return None;
        }
        self.last = Some(param);
        Some(param)
    }

    /// The last parameter block, if any effect was applied yet.
    pub(crate) fn current(&self) -> Option<[u8; 0x78]> {
        self.last
    }

    fn param(&self) -> [u8; 0x78] {
        let mut p = [0u8; 0x78];
        p[0] = 3; // both triggers, as the PS5 build always sets
        for (i, (mode, params)) in self.commands.iter().enumerate() {
            let at = 8 + 0x38 * i;
            p[at..at + 4].copy_from_slice(&mode.to_le_bytes());
            p[at + 8..at + 8 + 48].copy_from_slice(params);
        }
        p
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_explicit_values_turn_it_on() {
        assert!(enabled_from(Some("1")));
        assert!(enabled_from(Some(" on ")));
        assert!(!enabled_from(Some("0")));
        assert!(!enabled_from(Some("")));
        assert!(!enabled_from(None));
    }

    #[test]
    fn commands_from_the_web_app_parse_and_names_cannot_be_paths() {
        assert_eq!(
            parse_command("3 start 20261208-210000-larpcap-menu_test\n"),
            Some((
                3,
                Command::Start("20261208-210000-larpcap-menu_test".into())
            ))
        );
        assert_eq!(
            parse_command("3 start 20261208-210000-larpcap"),
            Some((3, Command::Start("20261208-210000-larpcap".into())))
        );
        assert_eq!(parse_command("4 stop"), Some((4, Command::Stop)));
        assert_eq!(parse_command("5 start ..\\evil"), None);
        assert_eq!(parse_command("5 start 20261208-larpcap-a/b"), None);
        assert_eq!(parse_command("5 start other-name"), None);
        assert_eq!(parse_command("5 stop now"), None);
        assert_eq!(parse_command("x stop"), None);
        assert_eq!(parse_command(""), None);
    }

    #[test]
    fn the_writer_starts_and_stops_files_on_command() {
        let dir = std::env::temp_dir().join(format!("larp-padcap-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let ctl = dir.join("larpcap.ctl");
        let state = dir.join("larpcap.state");
        // A command left from an earlier run is ignored.
        std::fs::write(&ctl, "7 start 20261208-000000-larpcap-stale\n").unwrap();
        let (tx, rx) = std::sync::mpsc::sync_channel(16);
        let folder = dir.clone();
        let writer = std::thread::spawn(move || write_loop(&folder, rx, Instant::now()));
        let wait = |want: &str| {
            for _ in 0..50 {
                let text = std::fs::read_to_string(&state).unwrap_or_default();
                if text.trim_end().ends_with(want) {
                    return text;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            panic!("no state {want}: {:?}", std::fs::read_to_string(&state));
        };
        assert!(wait("idle").starts_with("7 "));
        assert!(!dir.join("20261208-000000-larpcap-stale.bin").exists());
        // R2 set before the capture starts (as on the boat): the file must still say so.
        let mut r2 = [0u8; 16];
        r2[7] = 1;
        assert!(TRIGGERS.lock().unwrap().apply(7, 3, &r2).is_some());
        std::fs::write(&ctl, "8 start 20261208-000000-larpcap-menu\n").unwrap();
        wait("capturing 20261208-000000-larpcap-menu");
        assert!(on());
        tx.send(record(R_VIB, 0, 1, 0, 0, &[&[255, 0]])).unwrap();
        std::thread::sleep(Duration::from_millis(200));
        std::fs::write(&ctl, "9 stop\n").unwrap();
        wait("idle");
        assert!(!on());
        drop(tx);
        writer.join().unwrap();
        let bytes = std::fs::read(dir.join("20261208-000000-larpcap-menu.bin")).unwrap();
        assert_eq!(&bytes[..8], b"PADCAP1\0");
        let mut types = Vec::new();
        let mut at = 32;
        while at + HEADER <= bytes.len() {
            let len = u32::from_le_bytes(bytes[at + 8..at + 12].try_into().unwrap()) as usize;
            types.push(u16::from_le_bytes(
                bytes[at + 12..at + 14].try_into().unwrap(),
            ));
            at += len;
        }
        assert_eq!(at, bytes.len());
        assert_eq!(types[0], R_TEXT);
        assert_eq!(types[1], R_TRIG);
        // R2 (second command, at 8 + 0x38): mode 4, its parameter byte 7 = 1.
        let trig = 32 + u32::from_le_bytes(bytes[40..44].try_into().unwrap()) as usize;
        let param = &bytes[trig + HEADER..trig + HEADER + 0x78];
        assert_eq!(u32::from_le_bytes(param[0x40..0x44].try_into().unwrap()), 4);
        assert_eq!(param[0x48 + 7], 1);
        assert!(types.contains(&R_PCTIME) && types.contains(&R_VIB));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn records_are_laid_out_as_the_ps5_payload_writes_them() {
        let r = record(R_VIB, 7, 0x1122, 3, 4, &[&[0xaa, 0xbb], &[0xcc]]);
        assert_eq!(r.len(), 48);
        assert_eq!(u32::from_le_bytes(r[8..12].try_into().unwrap()), 48);
        assert_eq!(u16::from_le_bytes(r[12..14].try_into().unwrap()), R_VIB);
        assert_eq!(u16::from_le_bytes(r[14..16].try_into().unwrap()), 7);
        assert_eq!(u64::from_le_bytes(r[16..24].try_into().unwrap()), 0x1122);
        assert_eq!(u64::from_le_bytes(r[24..32].try_into().unwrap()), 3);
        assert_eq!(u64::from_le_bytes(r[32..40].try_into().unwrap()), 4);
        assert_eq!(&r[40..43], &[0xaa, 0xbb, 0xcc]);
        assert!(r[43..].iter().all(|&b| b == 0));
        assert_eq!(record(R_LRESET, 0, 0, 0, 0, &[]).len(), 40);
    }

    #[test]
    fn motor_bytes_follow_the_ps5_formula() {
        assert_eq!(motor_byte(0.0), 0);
        assert_eq!(motor_byte(1.0), 255);
        assert_eq!(motor_byte(2.0), 255);
        assert_eq!(motor_byte(0.5), 127);
        assert_eq!(motor_byte(-1.0), 0);
    }

    #[test]
    fn kinds_map_to_sony_modes_like_the_ps5_apply() {
        assert_eq!(sony_mode(2), Some((0, 0)));
        assert_eq!(sony_mode(4), Some((2, 3)));
        assert_eq!(sony_mode(7), Some((4, 10)));
        assert_eq!(sony_mode(9), Some((6, 11)));
        assert_eq!(sony_mode(6), None);
        assert_eq!(sony_mode(0), None);
    }

    #[test]
    fn trigger_param_matches_what_the_ps5_sent_in_the_boat_capture() {
        // padlog, on a boat: L2 mode 4 [0 0 0 0 0 0 0 2 1 1], R2 mode 4 [.. 1 0 0],
        // then both off with their old bytes kept ("rest").
        let mut s = TriggerState::new();
        let mut l2 = [0u8; 16];
        l2[..10].copy_from_slice(&[0, 0, 0, 0, 0, 0, 0, 2, 1, 1]);
        let mut r2 = [0u8; 16];
        r2[7] = 1;
        assert!(s.apply(7, 2, &l2).is_some());
        let p = s.apply(7, 3, &r2).unwrap();
        assert_eq!(p[0], 3);
        assert_eq!(u32::from_le_bytes(p[8..12].try_into().unwrap()), 4);
        assert_eq!(&p[16..26], &l2[..10]);
        assert_eq!(u32::from_le_bytes(p[0x40..0x44].try_into().unwrap()), 4);
        assert_eq!(p[0x48 + 7], 1);
        // The same again: nothing new to send.
        assert!(s.apply(7, 3, &r2).is_none());
        // Off keeps the parameter bytes, as the PS5 build does.
        let p = s.apply(2, 2, &[0; 16]).unwrap();
        assert_eq!(u32::from_le_bytes(p[8..12].try_into().unwrap()), 0);
        assert_eq!(&p[16..26], &l2[..10]);
        // A shorter mode overwrites only its own bytes.
        let p = s
            .apply(4, 2, &[9, 8, 7, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
            .unwrap();
        assert_eq!(&p[16..26], &[9, 8, 7, 0, 0, 0, 0, 2, 1, 1]);
        // Other targets and ignored kinds are not trigger changes.
        assert!(s.apply(7, 4, &l2).is_none());
        assert!(s.apply(6, 2, &l2).is_none());
    }
}
