//! xdg-desktop-portal rules for Wayland, pure so they are tested on any OS.
//! The D-Bus calls are in `portal_dbus` (Linux only).
//!
//! - ScreenCast: full screen is a monitor source; Private mode a window
//!   source, so the compositor streams that one window and nothing else.
//!   The user picks the source in the compositor's dialog.
//! - RemoteDesktop (drive mode): keyboard and pointer, in the same session
//!   as the screencast so absolute pointer positions map to the stream.
//! - GlobalShortcuts: the stop shortcut (see `monitor`).

use std::time::Duration;

use freefall_client_core::privacy::{TargetBinding, WindowInfo};

pub const DESTINATION: &str = "org.freedesktop.portal.Desktop";
pub const OBJECT: &str = "/org/freedesktop/portal/desktop";

/// ScreenCast source types.
pub const SOURCE_MONITOR: u32 = 1;
pub const SOURCE_WINDOW: u32 = 2;
/// RemoteDesktop device types.
pub const DEVICE_KEYBOARD: u32 = 1;
pub const DEVICE_POINTER: u32 = 2;
/// ScreenCast cursor mode: drawn into the frames (so the model sees it).
pub const CURSOR_EMBEDDED: u32 = 2;
/// How long a started stream may take to deliver its first frame.
pub const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(5);
/// How long an active capture may wait for a replacement frame after a resize.
pub const REFRESH_FRAME_TIMEOUT: Duration = Duration::from_secs(2);

pub fn source_type(private: bool) -> u32 {
    if private { SOURCE_WINDOW } else { SOURCE_MONITOR }
}

/// Embedded cursor mode when the ScreenCast portal advertises it in
/// `AvailableCursorModes`, otherwise `None` (omit `cursor_mode` instead of
/// letting `SelectSources` fail and close the session).
pub fn cursor_mode(available_modes: Option<u32>) -> Option<u32> {
    available_modes
        .filter(|m| m & CURSOR_EMBEDDED != 0)
        .map(|_| CURSOR_EMBEDDED)
}

/// The Request object a portal call will answer on: the sender's unique
/// name without ':' and with '.' as '_', then the handle token.
pub fn request_path(unique_name: &str, token: &str) -> String {
    let sender = unique_name.trim_start_matches(':').replace('.', "_");
    format!("{OBJECT}/request/{sender}/{token}")
}

/// Request.Response codes.
pub fn response(code: u32) -> Result<(), String> {
    match code {
        0 => Ok(()),
        1 => Err("the user cancelled the portal dialog (permission denied)".into()),
        other => Err(format!(
            "the portal request failed (code {other}); check portal permissions and try again"
        )),
    }
}

/// Private mode requires a confirmed window stream. Never accept a monitor
/// source or an unidentified source.
pub fn validate_private_source(stream: &Stream) -> Result<(), String> {
    match stream.source_type {
        Some(SOURCE_WINDOW) => Ok(()),
        Some(SOURCE_MONITOR) => Err("Private mode needs a window, and a whole screen was picked".into()),
        Some(other) => Err(format!(
            "Private mode needs a window, and the portal returned source type {other}"
        )),
        None => {
            Err("Private mode requires a confirmed window stream, but the portal did not identify the source".into())
        }
    }
}

/// One PipeWire stream the portal started.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Stream {
    pub node: u32,
    /// Position in the compositor's logical space (monitor sources).
    pub position: Option<[i32; 2]>,
    pub size: Option<[i32; 2]>,
    pub source_type: Option<u32>,
    /// `pipewire-serial` (ScreenCast v6). Unlike `node`, which can name
    /// another node in the client's own PipeWire connection, a serial is
    /// never reused. Older portals send none.
    pub serial: Option<u64>,
}

impl Stream {
    /// Where the stream's `[0, 0]` is in the points a session uses. A Private
    /// window stream is its own display, so its origin is `[0, 0]` wherever
    /// the window sits; a monitor stream starts at its `position`. Absolute
    /// pointer motion is relative to the stream, so input subtracts this.
    pub fn origin(&self, private: bool) -> [f64; 2] {
        if private {
            [0.0, 0.0]
        } else {
            self.position.unwrap_or([0, 0]).map(f64::from)
        }
    }

    /// `[x, y, w, h]` in logical points, from the stream properties (or the
    /// frame size when the compositor omits the size or reports an empty one).
    pub fn bounds(&self, frame: Option<[u32; 2]>) -> Option<[f64; 4]> {
        let [x, y] = self.position.unwrap_or([0, 0]);
        let [w, h] = match self.size {
            Some([w, h]) if w > 0 && h > 0 => [f64::from(w), f64::from(h)],
            _ => frame?.map(f64::from),
        };
        (w > 0.0 && h > 0.0).then_some([x as f64, y as f64, w, h])
    }
}

/// The window list a Wayland session can offer: in Private mode the one
/// window the user picked for the target, filling the stream. Wayland does
/// not say which process owns that window; the binding is the user's pick.
pub fn private_window(stream: &Stream, target: TargetBinding, frame: Option<[u32; 2]>) -> Vec<WindowInfo> {
    match (stream.source_type, stream.bounds(frame)) {
        (Some(SOURCE_WINDOW), Some(b)) => vec![WindowInfo {
            owner: target,
            rect: [0.0, 0.0, b[2], b[3]],
            on_screen: true,
        }],
        _ => Vec::new(),
    }
}

/// A node the portal's PipeWire remote lists: its global id and the
/// `object.serial` it carries, if any.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RemoteNode {
    pub id: u32,
    pub serial: Option<u64>,
}

/// What the capture stream links to (`target.object`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Link {
    /// A node serial: the portal's own (ScreenCast v6), or the one the
    /// remote lists for the node id that same portal session returned.
    Serial(u64),
    /// The portal session's node id, listed by the remote without a serial.
    Node(u32),
}

/// Picks the one node the capture may link to, from the portal session's
/// stream and the nodes its PipeWire remote lists. Never guesses: the
/// stream's serial, else its node id, must be listed, or this refuses
/// (public #1185, #1222).
pub fn link_target(stream: &Stream, remote: &[RemoteNode]) -> Result<Link, String> {
    if let Some(serial) = stream.serial {
        return match remote.iter().any(|n| n.serial == Some(serial)) {
            true => Ok(Link::Serial(serial)),
            false => Err(format!(
                "pipewire: the portal's stream (serial {serial}) is not in its PipeWire remote; \
                 refusing to capture, so no other camera or screen is linked"
            )),
        };
    }
    match remote.iter().find(|n| n.id == stream.node) {
        Some(RemoteNode { serial: Some(s), .. }) => Ok(Link::Serial(*s)),
        Some(n) => Ok(Link::Node(n.id)),
        None => Err(format!(
            "pipewire: the portal gave no stream serial (ScreenCast older than v6) and its node {} \
             is not in its PipeWire remote; refusing to capture, so no other camera or screen is linked",
            stream.node
        )),
    }
}

/// The error for a capture stream PipeWire put in its error state, sent at
/// once so the client stops instead of waiting out `FIRST_FRAME_TIMEOUT`.
/// "no more input formats" means the compositor and the client found no
/// video format in common (public #1495: niri requires a DMA-BUF modifier,
/// and Freefall can only read linear ones).
pub fn stream_failed(error: &str) -> String {
    if error.contains("no more input formats") {
        format!(
            "pipewire: the compositor offers no video format Freefall can read ({error}): it shares \
             only shared-memory or linear DMA-BUF frames in 32-bit RGB, and this compositor or GPU \
             offered neither; capture stopped"
        )
    } else {
        format!("pipewire: the capture stream failed ({error}); capture stopped")
    }
}

// ------------------------------------------------------------------ the share picker

/// How long one start may wait for the user in the desktop's share picker
/// (and its remote-control prompt), across every step of that start: one
/// bounded wait, so a picker nobody answers ends the run instead of hanging.
pub const PICKER_TIMEOUT: Duration = Duration::from_secs(60);

/// The start of the error when nobody answered the picker in time. Retries
/// look for it, so a picker nobody answered is not opened again.
pub const PICKER_TIMED_OUT: &str = "nobody answered the desktop's share picker";

/// The line printed before the portal may show its picker, so a run that
/// waits for a click says so (Hyprland's picker printed nothing, and the
/// run looked hung).
/// `restoring`: a saved choice is sent, so the picker shows only if the
/// desktop refuses it.
pub fn picker_line(private: Option<&str>, remote: bool, restoring: bool, wait: Duration) -> String {
    let what = match private {
        Some(name) => format!("the {name} window (Private mode shares only that window)"),
        None => "the screen to share (Freefall sees only what you pick there)".into(),
    };
    let control = if remote {
        ", and allow remote control (drive mode moves the pointer and types)"
    } else {
        ""
    };
    let start = if restoring {
        "asking your desktop for the share you picked before; if its share picker opens instead,"
    } else {
        "waiting for your desktop's share picker:"
    };
    format!(
        "{start} pick {what}{control}. Freefall waits {} s, then stops.",
        wait.as_secs()
    )
}

/// The error when the picker step `method` had no answer within `wait`.
pub fn picker_timed_out(method: &str, wait: Duration) -> String {
    format!(
        "{PICKER_TIMED_OUT} within {} s ({method}), so Freefall stopped: run it again and pick in the \
         picker, or press Cancel there",
        wait.as_secs()
    )
}

/// How long the next portal Response may take: what is left of the picker
/// wait when one is running (never less than zero), `otherwise` outside it.
pub fn response_wait(
    picker_until: Option<std::time::Instant>,
    now: std::time::Instant,
    otherwise: Duration,
) -> Duration {
    match picker_until {
        Some(until) => until.saturating_duration_since(now).max(PICKER_STEP_MIN),
        None => otherwise,
    }
}

/// Each picker step gets at least this long, so a user who picks near the
/// end of the wait still leaves the next step (Start) time to answer.
pub const PICKER_STEP_MIN: Duration = Duration::from_secs(10);

/// Wait for a portal Response that a helper thread forwards on `answered`.
/// `picker`: the wait is the user's (the picker error), not the portal's.
pub fn wait_response<T>(
    answered: &std::sync::mpsc::Receiver<Option<T>>,
    wait: Duration,
    method: &str,
    picker: bool,
) -> Result<T, String> {
    use std::sync::mpsc::RecvTimeoutError;
    match answered.recv_timeout(wait) {
        Ok(Some(msg)) => Ok(msg),
        Ok(None) | Err(RecvTimeoutError::Disconnected) => Err("the portal went away".into()),
        // The whole picker wait, not what was left of it for this step.
        Err(RecvTimeoutError::Timeout) if picker => Err(picker_timed_out(method, PICKER_TIMEOUT)),
        Err(RecvTimeoutError::Timeout) => Err(format!(
            "the portal did not answer {method} within {} s",
            wait.as_secs()
        )),
    }
}

/// Whether a failed SelectSources is asked again without an embedded
/// cursor: not after the user cancelled or nobody answered the picker
/// (that would show the picker a second time).
pub fn retry_without_cursor(error: &str) -> bool {
    !error.contains("cancelled") && !error.contains(PICKER_TIMED_OUT)
}

/// Whether a D-Bus error says the portal has no such interface: GDBus
/// answers Properties.Get with "No such interface", and a method call with
/// UnknownInterface or UnknownMethod naming it.
pub fn no_such_interface(error: &str) -> bool {
    error.contains("No such interface") || error.contains("UnknownInterface")
}

/// Drive mode on a desktop whose portal has no RemoteDesktop interface
/// (xdg-desktop-portal-hyprland, for one): said before any picker opens.
pub fn no_remote_desktop() -> String {
    "drive mode needs the desktop portal's RemoteDesktop interface to move the pointer and type, and \
     this desktop's portal has none (xdg-desktop-portal-hyprland does not offer it): dry-run, guide \
     and background (with --private) still work here"
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_picker_line_says_what_to_pick_and_how_long_it_waits() {
        let full = picker_line(None, false, false, PICKER_TIMEOUT);
        assert!(
            full.starts_with("waiting for your desktop's share picker: pick the screen"),
            "{full}"
        );
        assert!(full.ends_with("Freefall waits 60 s, then stops."), "{full}");
        assert!(!full.contains("remote control"));
        let private = picker_line(Some("gedit"), false, false, PICKER_TIMEOUT);
        assert!(
            private.contains("pick the gedit window (Private mode shares only that window)"),
            "{private}"
        );
        let drive = picker_line(None, true, false, PICKER_TIMEOUT);
        assert!(
            drive.contains("allow remote control (drive mode moves the pointer and types)"),
            "{drive}"
        );
        // A saved choice the desktop may refuse (GNOME shows its dialog then).
        let restoring = picker_line(None, false, true, PICKER_TIMEOUT);
        assert!(
            restoring.starts_with(
                "asking your desktop for the share you picked before; if its share picker opens instead, pick the screen"
            ),
            "{restoring}"
        );
    }

    #[test]
    fn a_picker_nobody_answers_ends_with_a_clear_error_within_the_wait() {
        // A fake portal that never answers: the helper thread keeps the
        // sender alive and sends nothing.
        let (tx, rx) = std::sync::mpsc::channel::<Option<u32>>();
        let started = std::time::Instant::now();
        let err = wait_response(&rx, Duration::from_millis(50), "SelectSources", true).unwrap_err();
        assert!(started.elapsed() < Duration::from_secs(5));
        assert!(
            err.starts_with(PICKER_TIMED_OUT) && err.contains("(SelectSources)"),
            "{err}"
        );
        // It names the whole wait, not what was left of it for this step.
        assert!(err.contains("within 60 s"), "{err}");
        assert!(!retry_without_cursor(&err) && !crate::restore::retry_without_token(true, &err));
        // Outside the picker, the portal's own timeout words.
        let err = wait_response(&rx, Duration::from_millis(10), "CreateSession", false).unwrap_err();
        assert_eq!(err, "the portal did not answer CreateSession within 0 s");
        drop(tx);
    }

    #[test]
    fn a_portal_that_answers_or_goes_away_is_told_apart_from_a_timeout() {
        let (tx, rx) = std::sync::mpsc::channel();
        tx.send(Some(7u32)).unwrap();
        assert_eq!(wait_response(&rx, Duration::from_secs(1), "Start", true), Ok(7));
        tx.send(None).unwrap();
        assert_eq!(
            wait_response(&rx, Duration::from_secs(1), "Start", true).unwrap_err(),
            "the portal went away"
        );
        drop(tx);
        assert_eq!(
            wait_response(&rx, Duration::from_secs(1), "Start", true).unwrap_err(),
            "the portal went away"
        );
    }

    #[test]
    fn the_picker_wait_is_shared_by_every_step_of_one_start() {
        let now = std::time::Instant::now();
        let until = Some(now + PICKER_TIMEOUT);
        assert_eq!(response_wait(until, now, Duration::from_secs(120)), PICKER_TIMEOUT);
        let later = now + Duration::from_secs(45);
        assert_eq!(
            response_wait(until, later, Duration::from_secs(120)),
            Duration::from_secs(15)
        );
        // A pick near the end still leaves the next step (Start) time to answer.
        assert_eq!(
            response_wait(until, now + Duration::from_secs(55), Duration::from_secs(120)),
            PICKER_STEP_MIN
        );
        assert_eq!(
            response_wait(until, now + Duration::from_secs(90), Duration::from_secs(120)),
            PICKER_STEP_MIN
        );
        assert_eq!(
            response_wait(None, now, Duration::from_secs(120)),
            Duration::from_secs(120)
        );
    }

    #[test]
    fn select_sources_is_asked_again_without_a_cursor_only_for_other_errors() {
        assert!(retry_without_cursor(
            "portal: org.freedesktop.DBus.Error.InvalidArgs: cursor_mode"
        ));
        assert!(!retry_without_cursor(&response(1).unwrap_err()));
        assert!(!retry_without_cursor(&picker_timed_out(
            "SelectSources",
            PICKER_TIMEOUT
        )));
    }

    #[test]
    fn a_portal_without_remote_desktop_is_recognised_and_names_the_modes_that_work() {
        // busctl on xdg-desktop-portal-hyprland: ScreenCast version 6, RemoteDesktop "No such interface".
        assert!(no_such_interface(
            "portal: org.freedesktop.DBus.Error.InvalidArgs: No such interface \u{201c}org.freedesktop.portal.RemoteDesktop\u{201d}"
        ));
        assert!(no_such_interface(
            "portal: org.freedesktop.DBus.Error.UnknownInterface: RemoteDesktop"
        ));
        assert!(!no_such_interface("portal: org.freedesktop.DBus.Error.NoReply"));
        let why = no_remote_desktop();
        assert!(
            why.starts_with("drive mode needs the desktop portal's RemoteDesktop interface"),
            "{why}"
        );
        assert!(
            why.contains("dry-run, guide and background (with --private) still work"),
            "{why}"
        );
    }

    fn node(id: u32, serial: Option<u64>) -> RemoteNode {
        RemoteNode { id, serial }
    }

    #[test]
    fn a_portal_serial_is_linked_by_serial_even_when_its_node_id_names_another_node() {
        // The portal said node 42, serial 900; in this connection id 42 is
        // a camera (serial 7). The link goes to serial 900 only.
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        let remote = [node(42, Some(7)), node(57, Some(900))];
        assert_eq!(link_target(&stream, &remote), Ok(Link::Serial(900)));
    }

    #[test]
    fn a_portal_serial_the_remote_does_not_list_is_refused() {
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        // Same id, other serial: still refused, never matched by id.
        let err = link_target(&stream, &[node(42, Some(7))]).unwrap_err();
        assert!(err.contains("serial 900") && err.contains("refusing"), "{err}");
        assert!(link_target(&stream, &[]).is_err());
    }

    #[test]
    fn without_a_serial_only_the_sessions_own_node_id_is_linked() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // The remote's serial for that id pins the link to that node.
        assert_eq!(
            link_target(&stream, &[node(7, Some(1)), node(42, Some(900))]),
            Ok(Link::Serial(900))
        );
        // A remote with no serials: the id itself.
        assert_eq!(
            link_target(&stream, &[node(7, None), node(42, None)]),
            Ok(Link::Node(42))
        );
    }

    #[test]
    fn without_a_serial_an_unlisted_node_id_is_refused() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // Another node is listed (a camera, say); it is never picked.
        for remote in [vec![node(7, Some(1))], vec![node(43, None)], Vec::new()] {
            let err = link_target(&stream, &remote).unwrap_err();
            assert!(
                err.contains("no stream serial") && err.contains("node 42") && err.contains("refusing"),
                "{err}"
            );
        }
    }

    #[test]
    fn only_use_frame_dimensions_when_portal_size_is_unavailable() {
        let mut stream = Stream {
            position: Some([-800, 10]),
            ..Stream::default()
        };
        let frame = Some([1600, 1200]);
        for size in [None, Some([0, 0]), Some([800, 0]), Some([-1, 600])] {
            stream.size = size;
            assert_eq!(stream.bounds(None), None);
            assert_eq!(stream.bounds(Some([0, 600])), None);
            assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 1600.0, 1200.0]));
        }

        // Keep logical dimensions on a scaled display.
        stream.size = Some([800, 600]);
        assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 800.0, 600.0]));
    }

    #[test]
    fn a_failed_format_negotiation_stops_at_once_with_a_clear_error() {
        // public #1495: the link fails with "no more input formats"; the
        // stream's error state fails the frame slot and ends the wait right
        // away, not after FIRST_FRAME_TIMEOUT.
        let slot = std::sync::Arc::new(crate::frames::FrameSlot::new());
        let shared = slot.clone();
        let worker = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(20));
            shared.fail(stream_failed("no more input formats"));
        });
        let start = std::time::Instant::now();
        let err = slot.wait_frame(FIRST_FRAME_TIMEOUT).unwrap_err();
        worker.join().unwrap();
        assert!(start.elapsed() < Duration::from_secs(2), "{:?}", start.elapsed());
        assert!(!err.contains("no frame from the compositor"), "{err}");
        assert!(err.contains("no video format Freefall can read"), "{err}");
        assert!(err.contains("no more input formats"), "{err}");
        assert!(err.contains("capture stopped"), "{err}");
    }

    #[test]
    fn other_stream_errors_keep_pipewires_message() {
        let err = stream_failed("error alloc buffers: Invalid argument");
        assert_eq!(
            err,
            "pipewire: the capture stream failed (error alloc buffers: Invalid argument); capture stopped"
        );
    }

    /// KDE Plasma on Wayland: a window stream's portal properties carry no
    /// size (or 0 x 0). Private mode has no window until the first frame,
    /// and then the window fills the frame. A frame that arrives on the
    /// PipeWire thread reaches the capture side through the shared
    /// `FrameSlot` (public #801's case, on #365's first-frame wait).
    #[test]
    fn kde_window_stream_without_a_size_gets_its_window_from_the_first_frame() {
        use crate::frames::{FrameSlot, RawFrame};
        use crate::pixels::PixelFormat;

        let t = TargetBinding { pid: 7, start_time: 8 };
        for size in [None, Some([0, 0])] {
            let kde = Stream {
                node: 52,
                position: None,
                size,
                source_type: Some(SOURCE_WINDOW),
                serial: None,
            };
            let slot = std::sync::Arc::new(FrameSlot::private());
            assert!(private_window(&kde, t, slot.latest_size().unwrap()).is_empty());

            let shared = slot.clone();
            let worker = std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(20));
                shared.put(RawFrame {
                    width: 750,
                    height: 444,
                    stride: 750 * 4,
                    format: PixelFormat::BGRX,
                    data: vec![0x80; 750 * 444 * 4],
                });
            });
            let first = slot.wait_frame(FIRST_FRAME_TIMEOUT).unwrap();
            worker.join().unwrap();
            assert_eq!(
                private_window(&kde, t, Some([first.width, first.height])),
                vec![WindowInfo {
                    owner: t,
                    rect: [0.0, 0.0, 750.0, 444.0],
                    on_screen: true
                }]
            );
        }
    }

    #[test]
    fn paths_codes_and_streams() {
        assert_eq!(
            request_path(":1.42", "ff_1"),
            "/org/freedesktop/portal/desktop/request/1_42/ff_1"
        );
        assert!(response(0).is_ok());
        assert!(response(1).unwrap_err().contains("cancelled"));
        assert!(response(2).is_err());
        assert_eq!(source_type(true), SOURCE_WINDOW);
        assert_eq!(cursor_mode(Some(3)), Some(CURSOR_EMBEDDED));
        assert_eq!(cursor_mode(Some(1)), None);
        assert_eq!(cursor_mode(None), None);
        let monitor = Stream {
            node: 40,
            position: Some([1920, 0]),
            size: Some([2560, 1440]),
            source_type: Some(SOURCE_MONITOR),
            serial: None,
        };
        assert_eq!(monitor.bounds(None), Some([1920.0, 0.0, 2560.0, 1440.0]));
        assert_eq!(monitor.origin(false), [1920.0, 0.0]);
        // A window stream that reports where the window sits (KDE does) is
        // still its own display: pointer points are already window-relative.
        let moved_window = Stream {
            node: 42,
            position: Some([1920, 100]),
            size: Some([800, 600]),
            source_type: Some(SOURCE_WINDOW),
            serial: None,
        };
        assert_eq!(moved_window.origin(true), [0.0, 0.0]);
        assert_eq!(moved_window.origin(false), [1920.0, 100.0]);
        assert_eq!(Stream::default().origin(false), [0.0, 0.0]);
        let t = TargetBinding { pid: 5, start_time: 6 };
        assert!(
            private_window(&monitor, t, None).is_empty(),
            "a monitor stream is never a Private-mode window"
        );
        let window = Stream {
            node: 41,
            position: None,
            size: None,
            source_type: Some(SOURCE_WINDOW),
            serial: None,
        };
        assert_eq!(window.bounds(None), None);
        let empty = Stream {
            size: Some([0, 0]),
            ..window.clone()
        };
        assert_eq!(empty.bounds(None), None, "a 0x0 stream size is empty");
        assert_eq!(empty.bounds(Some([800, 600])), Some([0.0, 0.0, 800.0, 600.0]));
        assert!(validate_private_source(&window).is_ok());
        assert!(validate_private_source(&monitor).unwrap_err().contains("whole screen"));
        let unknown = Stream {
            source_type: None,
            ..window.clone()
        };
        assert!(
            validate_private_source(&unknown)
                .unwrap_err()
                .contains("did not identify")
        );
        let w = private_window(&window, t, Some([800, 600]));
        assert_eq!(
            w,
            vec![WindowInfo {
                owner: t,
                rect: [0.0, 0.0, 800.0, 600.0],
                on_screen: true
            }]
        );
    }
}
