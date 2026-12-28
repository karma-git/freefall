//! Pure-Rust `/dev/input/event*` stop and user-takeover monitor for Linux.
//!
//! Used as a fallback on Wayland when the desktop portal's `GlobalShortcuts`
//! interface is unavailable or rejects an unsandboxed client. Reads physical
//! keyboards and pointers (skipping virtual/uinput bus devices) when the user
//! has read access to `/dev/input/event*` (for example via the `input` group).

use std::fs::{self, File, OpenOptions};
use std::io::Read;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::mpsc::Sender;
use std::time::Instant;

use freefall_client_core::safety::{UserEvent, UserEventKind};

use crate::monitor::Signal;

const EV_KEY: u16 = 0x01;
const EV_REL: u16 = 0x02;
const EV_ABS: u16 = 0x03;

const KEY_ESC: u16 = 1;
const BTN_MOUSE_MIN: u16 = 0x110;
const BTN_MOUSE_MAX: u16 = 0x11f;

const REL_X: u16 = 0x00;
const REL_Y: u16 = 0x01;
const REL_HWHEEL: u16 = 0x06;
const REL_WHEEL: u16 = 0x08;
const REL_WHEEL_HI_RES: u16 = 0x0b;
const REL_HWHEEL_HI_RES: u16 = 0x0c;

const ABS_X: u16 = 0x00;
const ABS_Y: u16 = 0x01;

const BUS_VIRTUAL: u16 = 0x0006;

const INPUT_EVENT_SIZE: usize = std::mem::size_of::<usize>() * 2 + 8;
const TYPE_OFFSET: usize = std::mem::size_of::<usize>() * 2;

const O_NONBLOCK: i32 = 0o4000;
const F_GETFL: i32 = 3;
const F_SETFL: i32 = 4;
const POLLIN: i16 = 0x0001;
const POLLERR: i16 = 0x0008;
const POLLHUP: i16 = 0x0010;
const POLLNVAL: i16 = 0x0020;

/// True when `poll()` reports that an input device fd disconnected or failed.
pub fn is_dead_revents(revents: i16) -> bool {
    (revents & (POLLERR | POLLHUP | POLLNVAL)) != 0
}

#[repr(C)]
struct PollFd {
    fd: i32,
    events: i16,
    revents: i16,
}

unsafe extern "C" {
    fn fcntl(fd: i32, cmd: i32, ...) -> i32;
    fn poll(fds: *mut PollFd, nfds: usize, timeout: i32) -> i32;
}

/// Decoded kernel `struct input_event` payload fields.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RawEvent {
    pub ev_type: u16,
    pub code: u16,
    pub value: i32,
}

/// Decodes complete `struct input_event` frames from raw bytes.
pub fn decode_events(buf: &[u8]) -> Vec<RawEvent> {
    buf.as_chunks::<INPUT_EVENT_SIZE>()
        .0
        .iter()
        .map(|chunk| RawEvent {
            ev_type: u16::from_ne_bytes([chunk[TYPE_OFFSET], chunk[TYPE_OFFSET + 1]]),
            code: u16::from_ne_bytes([chunk[TYPE_OFFSET + 2], chunk[TYPE_OFFSET + 3]]),
            value: i32::from_ne_bytes([
                chunk[TYPE_OFFSET + 4],
                chunk[TYPE_OFFSET + 5],
                chunk[TYPE_OFFSET + 6],
                chunk[TYPE_OFFSET + 7],
            ]),
        })
        .collect()
}

/// Maps one kernel input event into the session's `UserEvent` model.
pub fn to_user_event(ev: &RawEvent, t: f64) -> Option<UserEvent> {
    let kind = match ev.ev_type {
        EV_KEY => {
            if (BTN_MOUSE_MIN..=BTN_MOUSE_MAX).contains(&ev.code) {
                match ev.value {
                    1 => UserEventKind::MouseDown,
                    0 => UserEventKind::MouseUp,
                    _ => return None,
                }
            } else {
                match ev.value {
                    1 => UserEventKind::KeyDown {
                        escape: ev.code == KEY_ESC,
                    },
                    0 => UserEventKind::KeyUp,
                    _ => return None,
                }
            }
        }
        EV_REL => match ev.code {
            REL_X | REL_Y => UserEventKind::MouseMove,
            REL_WHEEL | REL_HWHEEL | REL_WHEEL_HI_RES | REL_HWHEEL_HI_RES => UserEventKind::Scroll,
            _ => return None,
        },
        EV_ABS => match ev.code {
            ABS_X | ABS_Y => UserEventKind::MouseMove,
            _ => return None,
        },
        _ => return None,
    };
    Some(UserEvent { kind, tag: 0, t })
}

/// Checks sysfs metadata for whether an input event node is a physical keyboard/pointer.
pub fn is_physical_input_device(ev_caps_hex: Option<&str>, bustype_hex: Option<&str>) -> bool {
    let Some(ev_hex) = ev_caps_hex else {
        return false;
    };
    let Ok(ev_mask) = u64::from_str_radix(ev_hex.trim(), 16) else {
        return false;
    };
    // Require EV_KEY (0x02), EV_REL (0x04), or EV_ABS (0x08).
    if (ev_mask & 0x0e) == 0 {
        return false;
    }
    if let Some(bus_hex) = bustype_hex
        && let Ok(bus) = u16::from_str_radix(bus_hex.trim(), 16)
        && (bus == BUS_VIRTUAL || bus == 0)
    {
        return false;
    }
    true
}

fn candidate_devices(sys_input_dir: &Path, dev_input_dir: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(sys_input_dir) else {
        return Vec::new();
    };
    let mut paths = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name_str) = name.to_str() else {
            continue;
        };
        if !name_str.starts_with("event") {
            continue;
        }
        let dev_dir = entry.path().join("device");
        let ev_caps = fs::read_to_string(dev_dir.join("capabilities/ev")).ok();
        let bus = fs::read_to_string(dev_dir.join("id/bustype")).ok();
        if is_physical_input_device(ev_caps.as_deref(), bus.as_deref()) {
            paths.push(dev_input_dir.join(name_str));
        }
    }
    paths.sort();
    paths
}

fn set_nonblocking(file: &File) {
    let fd = file.as_raw_fd();
    // SAFETY: `fd` is an open file descriptor owned by `file`.
    unsafe {
        let flags = fcntl(fd, F_GETFL);
        if flags >= 0 {
            let _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK);
        }
    }
}

/// Start watching physical `/dev/input/event*` devices in a background thread.
/// Sends keyboard/mouse activity (including `Esc` twice stop detection) over `tx`.
pub fn start_monitor(tx: Sender<Signal>) -> Result<(), String> {
    let candidates = candidate_devices(Path::new("/sys/class/input"), Path::new("/dev/input"));
    let mut files = Vec::new();
    for path in candidates {
        if let Ok(file) = OpenOptions::new().read(true).open(&path) {
            set_nonblocking(&file);
            files.push(file);
        }
    }
    if files.is_empty() {
        return Err(
            "cannot open any /dev/input/event* device (add your user to the 'input' group or configure GlobalShortcuts)"
                .into(),
        );
    }

    std::thread::Builder::new()
        .name("freefall-evdev-monitor".into())
        .spawn(move || monitor_loop(files, tx))
        .map_err(|e| format!("failed to start evdev monitor thread: {e}"))?;
    Ok(())
}

fn monitor_loop(mut files: Vec<File>, tx: Sender<Signal>) {
    let start = Instant::now();
    let mut buf = [0u8; INPUT_EVENT_SIZE * 32];
    loop {
        let mut pfds: Vec<PollFd> = files
            .iter()
            .map(|f| PollFd {
                fd: f.as_raw_fd(),
                events: POLLIN,
                revents: 0,
            })
            .collect();
        // SAFETY: `pfds` points to valid PollFd structs wrapping live fds in `files`.
        let rc = unsafe { poll(pfds.as_mut_ptr(), pfds.len(), 500) };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }
        if rc == 0 {
            continue;
        }
        let mut dead = Vec::new();
        for (idx, pfd) in pfds.iter().enumerate() {
            if is_dead_revents(pfd.revents) {
                dead.push(idx);
                continue;
            }
            if (pfd.revents & POLLIN) == 0 {
                continue;
            }
            loop {
                match files[idx].read(&mut buf) {
                    Ok(0) => {
                        dead.push(idx);
                        break;
                    }
                    Ok(n) => {
                        let t = start.elapsed().as_secs_f64();
                        for raw in decode_events(&buf[..n]) {
                            if let Some(ev) = to_user_event(&raw, t)
                                && tx.send(Signal::User(ev)).is_err()
                            {
                                return;
                            }
                        }
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                    Err(_) => {
                        dead.push(idx);
                        break;
                    }
                }
            }
        }
        if !dead.is_empty() {
            dead.sort_unstable();
            dead.dedup();
            for idx in dead.into_iter().rev() {
                files.swap_remove(idx);
            }
            if files.is_empty() {
                // Fail closed: stop driving if all monitored input devices disappeared.
                let _ = tx.send(Signal::Stop);
                return;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn encode_event(ev_type: u16, code: u16, value: i32) -> Vec<u8> {
        let mut buf = vec![0u8; INPUT_EVENT_SIZE];
        buf[TYPE_OFFSET..TYPE_OFFSET + 2].copy_from_slice(&ev_type.to_ne_bytes());
        buf[TYPE_OFFSET + 2..TYPE_OFFSET + 4].copy_from_slice(&code.to_ne_bytes());
        buf[TYPE_OFFSET + 4..TYPE_OFFSET + 8].copy_from_slice(&value.to_ne_bytes());
        buf
    }

    #[test]
    fn decodes_keyboard_mouse_and_scroll_events() {
        let mut bytes = Vec::new();
        bytes.extend(encode_event(EV_KEY, KEY_ESC, 1));
        bytes.extend(encode_event(EV_KEY, KEY_ESC, 2)); // auto-repeat ignored
        bytes.extend(encode_event(EV_KEY, KEY_ESC, 0));
        bytes.extend(encode_event(EV_KEY, BTN_MOUSE_MIN, 1));
        bytes.extend(encode_event(EV_REL, REL_X, 5));
        bytes.extend(encode_event(EV_REL, REL_WHEEL, -1));
        bytes.extend(encode_event(0, 0, 0)); // EV_SYN ignored

        let decoded = decode_events(&bytes);
        assert_eq!(decoded.len(), 7);
        let mapped: Vec<UserEventKind> = decoded
            .iter()
            .filter_map(|e| to_user_event(e, 1.0).map(|u| u.kind))
            .collect();
        assert_eq!(
            mapped,
            vec![
                UserEventKind::KeyDown { escape: true },
                UserEventKind::KeyUp,
                UserEventKind::MouseDown,
                UserEventKind::MouseMove,
                UserEventKind::Scroll,
            ]
        );
    }

    #[test]
    fn filters_virtual_and_non_input_devices() {
        assert!(is_physical_input_device(Some("120013"), Some("0003")));
        assert!(is_physical_input_device(Some("17"), Some("0003")));
        assert!(!is_physical_input_device(Some("120013"), Some("0006"))); // BUS_VIRTUAL
        assert!(!is_physical_input_device(Some("21"), Some("0000"))); // jack switch
        assert!(!is_physical_input_device(None, Some("0003")));
    }

    #[test]
    fn dead_poll_flags_are_detected() {
        assert!(!is_dead_revents(0));
        assert!(!is_dead_revents(POLLIN));
        assert!(is_dead_revents(POLLHUP));
        assert!(is_dead_revents(POLLERR));
        assert!(is_dead_revents(POLLIN | POLLHUP));
        assert!(is_dead_revents(POLLNVAL));
    }
}
