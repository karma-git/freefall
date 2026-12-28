//! Wayland backends over xdg-desktop-portal (Linux only): ScreenCast capture
//! (frames from PipeWire), RemoteDesktop input for drive mode, and the
//! GlobalShortcuts stop shortcut.
//!
//! Never run on real Linux by its author: cross-checked from macOS. Needs a
//! portal backend (GNOME, KDE, wlroots, Hyprland) and, for frames, the
//! `pipewire` feature.

use std::collections::HashMap;
use std::rc::Rc;
use std::sync::mpsc::Sender;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame, Input};
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo};
use freefall_client_core::protocol::{DisplayInfo, Mode};
use zbus::blocking::Connection;
use zbus::proxy::CacheProperties;
use zbus::zvariant::{ObjectPath, OwnedFd, OwnedObjectPath, OwnedValue, Value};

use crate::input::{self, Op};
use crate::keysyms;
use crate::monitor;
use crate::pixels::{self, Canvas};
use crate::portal::{self, DESTINATION, OBJECT, Stream};
use crate::restore;

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("portal: {err}")
}

type Options<'a> = HashMap<&'a str, Value<'a>>;

/// One portal session on the session bus (closed when dropped).
pub struct Portal {
    conn: Connection,
    tokens: u32,
    /// While a start's picker steps run: when the user's time is up
    /// (`portal::PICKER_TIMEOUT`, one wait for all of them).
    picker_until: Option<Instant>,
}

/// A portal method call itself (not the user's answer) must not hang.
const CALL_TIMEOUT: Duration = Duration::from_secs(10);
/// How long any other Response may take (the GlobalShortcuts dialog).
const RESPONSE_TIMEOUT: Duration = Duration::from_secs(120);

impl Portal {
    pub fn connect() -> Result<Portal, String> {
        let conn = zbus::blocking::connection::Builder::session()
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        Ok(Portal {
            conn,
            tokens: 0,
            picker_until: None,
        })
    }

    /// Drive mode needs RemoteDesktop; say so before any picker opens when
    /// the portal has none (xdg-desktop-portal-hyprland). Other errors are
    /// left to the calls that follow.
    fn require_remote_desktop(&self) -> Result<(), String> {
        let asked = self.conn.call_method(
            Some(DESTINATION),
            OBJECT,
            Some("org.freedesktop.DBus.Properties"),
            "Get",
            &(RD, "version"),
        );
        match asked {
            Err(err) if portal::no_such_interface(&err.to_string()) => Err(portal::no_remote_desktop()),
            _ => Ok(()),
        }
    }

    fn token(&mut self) -> String {
        self.tokens += 1;
        format!("freefall_{}_{}", std::process::id(), self.tokens)
    }

    /// Call a portal method that answers through a Request object, and wait
    /// for its Response (the user may be looking at a dialog).
    fn request<B>(
        &self,
        iface: &str,
        method: &str,
        token: &str,
        body: &B,
    ) -> Result<HashMap<String, OwnedValue>, String>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        let unique = self
            .conn
            .unique_name()
            .ok_or("no unique name on the session bus")?
            .to_string();
        let path = portal::request_path(&unique, token);
        let proxy = zbus::blocking::proxy::Builder::<zbus::blocking::Proxy>::new(&self.conn)
            .destination(DESTINATION)
            .map_err(e)?
            .path(path)
            .map_err(e)?
            .interface("org.freedesktop.portal.Request")
            .map_err(e)?
            .cache_properties(CacheProperties::No)
            .build()
            .map_err(e)?;
        // Subscribe before the call so the Response can not be missed; wait
        // for it on a helper thread so a portal that never answers times out.
        let mut responses = proxy.receive_signal("Response").map_err(e)?;
        let (answer, answered) = std::sync::mpsc::channel();
        std::thread::Builder::new()
            .name("freefall-portal-response".into())
            .spawn(move || {
                let _ = answer.send(responses.next());
            })
            .map_err(|err| format!("portal thread: {err}"))?;
        self.conn
            .call_method(Some(DESTINATION), OBJECT, Some(iface), method, body)
            .map_err(e)?;
        let wait = portal::response_wait(self.picker_until, Instant::now(), RESPONSE_TIMEOUT);
        let msg = portal::wait_response(&answered, wait, method, self.picker_until.is_some()).inspect_err(|_| {
            // Take the dialog away: the run is ending without an answer. No
            // reply is awaited: a portal busy with its picker may answer
            // nothing until the picker closes.
            close_request(&self.conn, proxy.path());
        })?;
        let (code, results): (u32, HashMap<String, OwnedValue>) = msg.body().deserialize().map_err(e)?;
        portal::response(code)?;
        Ok(results)
    }

    fn session_handle(results: &HashMap<String, OwnedValue>) -> Result<OwnedObjectPath, String> {
        let v = results.get("session_handle").ok_or("no session handle")?;
        let s: String = match &**v {
            Value::Str(s) => s.to_string(),
            Value::ObjectPath(p) => p.to_string(),
            _ => return Err("bad session handle".into()),
        };
        OwnedObjectPath::try_from(s).map_err(e)
    }

    fn available_cursor_modes(&self, iface: &str) -> Option<u32> {
        let reply = self
            .conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some("org.freedesktop.DBus.Properties"),
                "Get",
                &(iface, "AvailableCursorModes"),
            )
            .ok()?;
        let v: OwnedValue = reply.body().deserialize().ok()?;
        u32::try_from(v).ok()
    }

    fn create_session(&mut self, iface: &str) -> Result<OwnedObjectPath, String> {
        let token = self.token();
        let session_token = self.token();
        let mut o = Options::new();
        o.insert("handle_token", Value::from(token.as_str()));
        o.insert("session_handle_token", Value::from(session_token.as_str()));
        let r = self.request(iface, "CreateSession", &token, &(o,))?;
        Self::session_handle(&r)
    }

    /// Start a screencast (and, for drive mode, remote input in the same
    /// session). `private` is the `--private` name in Private mode (a window
    /// source), None for full screen. Shows the compositor's picker unless a
    /// saved restore token for this kind of session still works (public
    /// #2608, `restore`).
    pub fn start(self, private: Option<&str>, remote: bool) -> Result<PortalSession, String> {
        self.start_scoped(private, remote, None)
    }

    pub(crate) fn start_scoped(
        mut self,
        private: Option<&str>,
        remote: bool,
        instance: Option<&str>,
    ) -> Result<PortalSession, String> {
        if remote {
            self.require_remote_desktop()?;
        }
        let key = restore::Key::new(remote, private.map(|name| instance.unwrap_or(name)));
        let store = restore::store_for(&key);
        let (session, restored) = restore::start_with(store.as_ref(), &key, |token| {
            // The portal may show its picker (always without a saved choice,
            // and when the desktop refuses one): say so before waiting on it.
            println!(
                "{}",
                portal::picker_line(private, remote, token.is_some(), portal::PICKER_TIMEOUT)
            );
            self.start_once(private.is_some(), remote, token)
        })?;
        // A remembered window skips the picker: say which, and how to pick again.
        if let (true, Some(s)) = (restored, &store)
            && let Some(line) = restore::restored_line(&key, s)
        {
            println!("{line}");
        }
        Ok(session)
    }

    /// One try at the whole portal sequence, sending `restore_token` when
    /// given: the session and the new token `Start` returned.
    fn start_once(
        &mut self,
        private: bool,
        remote: bool,
        restore_token: Option<&str>,
    ) -> Result<(PortalSession, Option<String>), String> {
        let session = self.create_session(if remote { RD } else { SC })?;
        self.picker_until = Some(Instant::now() + portal::PICKER_TIMEOUT);
        let started = self.select_and_start(&session, private, remote, restore_token);
        self.picker_until = None;
        if started.is_err() {
            // A session left open would keep its grant (and an indicator).
            close_session(&self.conn, &session);
        }
        let (stream, fd, new_token) = started?;
        Ok((
            PortalSession {
                conn: self.conn.clone(),
                handle: session,
                stream,
                fd: Some(fd),
            },
            new_token,
        ))
    }

    fn select_and_start(
        &mut self,
        session: &OwnedObjectPath,
        private: bool,
        remote: bool,
        restore_token: Option<&str>,
    ) -> Result<(Stream, OwnedFd, Option<String>), String> {
        let handle = ObjectPath::from(session);
        if remote {
            let token = self.token();
            let mut o = Options::new();
            o.insert("handle_token", Value::from(token.as_str()));
            o.insert("types", Value::from(portal::DEVICE_KEYBOARD | portal::DEVICE_POINTER));
            add_restore(&mut o, remote, restore::Step::SelectDevices, restore_token);
            self.request(RD, "SelectDevices", &token, &(&handle, o))?;
        }
        let available_cursor_modes = self.available_cursor_modes(SC);
        // Only ask for an embedded cursor if the portal advertises it (or does
        // not expose AvailableCursorModes); avoids failing SelectSources and
        // closing the session on backends that lack embedded cursor support.
        let want_cursor = available_cursor_modes.is_none() || portal::cursor_mode(available_cursor_modes).is_some();
        let sources = |token: &str, cursor: bool| {
            let mut o = Options::new();
            o.insert("handle_token", Value::from(token.to_string()));
            o.insert("types", Value::from(portal::source_type(private)));
            o.insert("multiple", Value::from(false));
            if cursor {
                o.insert("cursor_mode", Value::from(portal::CURSOR_EMBEDDED));
            }
            add_restore(&mut o, remote, restore::Step::SelectSources, restore_token);
            o
        };
        let token = self.token();
        match self.request(SC, "SelectSources", &token, &(&handle, sources(&token, want_cursor))) {
            Ok(_) => {}
            // Some backends do not offer an embedded cursor: ask without it,
            // but never reopen a picker the user cancelled or left unanswered.
            Err(err) if want_cursor && portal::retry_without_cursor(&err) => {
                let token = self.token();
                self.request(SC, "SelectSources", &token, &(&handle, sources(&token, false)))?;
            }
            Err(err) => return Err(err),
        }
        let token = self.token();
        let mut o = Options::new();
        o.insert("handle_token", Value::from(token.as_str()));
        let results = self.request(if remote { RD } else { SC }, "Start", &token, &(&handle, "", o))?;
        let streams = results.get("streams").map(|v| parse_streams(v)).unwrap_or_default();
        let stream = streams.into_iter().next().ok_or("the portal started no stream")?;
        if private {
            portal::validate_private_source(&stream)?;
        }
        let new_token = results.get("restore_token").and_then(|v| match &**v {
            Value::Str(s) => Some(s.to_string()),
            _ => None,
        });
        let fd: OwnedFd = self
            .conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some(SC),
                "OpenPipeWireRemote",
                &(&handle, Options::new()),
            )
            .map_err(e)?
            .body()
            .deserialize()
            .map_err(e)?;
        Ok((stream, fd, new_token))
    }
}

const SC: &str = "org.freedesktop.portal.ScreenCast";
const RD: &str = "org.freedesktop.portal.RemoteDesktop";

/// `persist_mode` and the saved `restore_token`, on the call `restore`
/// says this kind of session is remembered on.
fn add_restore(o: &mut Options<'_>, remote: bool, step: restore::Step, token: Option<&str>) {
    for (k, v) in restore::options(remote, step, token) {
        let v = match v {
            restore::Opt::U32(n) => Value::from(n),
            restore::Opt::Str(s) => Value::from(s),
        };
        o.insert(k, v);
    }
}

/// Request.Close on `path`, sent without waiting for a reply.
fn close_request(conn: &Connection, path: &ObjectPath<'_>) {
    let msg = zbus::message::Message::method_call(path.clone(), "Close")
        .and_then(|b| b.destination(DESTINATION))
        .and_then(|b| b.interface("org.freedesktop.portal.Request"))
        .and_then(|b| b.with_flags(zbus::message::Flags::NoReplyExpected))
        .and_then(|b| b.build(&()));
    if let Ok(msg) = msg {
        let _ = conn.send(&msg);
    }
}

fn close_session(conn: &Connection, handle: &OwnedObjectPath) {
    let _ = conn.call_method(
        Some(DESTINATION),
        handle,
        Some("org.freedesktop.portal.Session"),
        "Close",
        &(),
    );
}

fn parse_streams(v: &Value) -> Vec<Stream> {
    let v = if let Value::Value(inner) = v { &**inner } else { v };
    let Value::Array(items) = v else { return Vec::new() };
    let mut out = Vec::new();
    for item in items.iter() {
        let item = if let Value::Value(inner) = item { &**inner } else { item };
        let Value::Structure(s) = item else { continue };
        let (Some(Value::U32(node)), Some(Value::Dict(props))) = (s.fields().first(), s.fields().get(1)) else {
            continue;
        };
        let mut stream = Stream {
            node: *node,
            ..Default::default()
        };
        for (k, val) in props.iter() {
            let val = if let Value::Value(inner) = val { &**inner } else { val };
            let pair = |v: &Value| match v {
                Value::Structure(p) => match p.fields() {
                    [Value::I32(a), Value::I32(b)] => Some([*a, *b]),
                    _ => None,
                },
                _ => None,
            };
            match (k, val) {
                (Value::Str(k), v) if k.as_str() == "position" => stream.position = pair(v),
                (Value::Str(k), v) if k.as_str() == "size" => stream.size = pair(v),
                (Value::Str(k), Value::U32(t)) if k.as_str() == "source_type" => stream.source_type = Some(*t),
                (Value::Str(k), Value::U64(n)) if k.as_str() == "pipewire-serial" => stream.serial = Some(*n),
                _ => {}
            }
        }
        out.push(stream);
    }
    out
}

/// BindShortcuts results: `shortcuts` is `a(sa{sv})`; each id with its
/// `trigger_description` (empty when the compositor gives none).
fn parse_shortcuts(v: &Value) -> Vec<(String, String)> {
    let v = if let Value::Value(inner) = v { &**inner } else { v };
    let Value::Array(items) = v else { return Vec::new() };
    let mut out = Vec::new();
    for item in items.iter() {
        let item = if let Value::Value(inner) = item { &**inner } else { item };
        let Value::Structure(s) = item else { continue };
        let (Some(Value::Str(id)), Some(Value::Dict(props))) = (s.fields().first(), s.fields().get(1)) else {
            continue;
        };
        let mut trigger = String::new();
        for (k, val) in props.iter() {
            let val = if let Value::Value(inner) = val { &**inner } else { val };
            if let (Value::Str(k), Value::Str(t)) = (k, val)
                && k.as_str() == "trigger_description"
            {
                trigger = t.to_string();
            }
        }
        out.push((id.to_string(), trigger));
    }
    out
}

/// A started screencast (and remote desktop) session.
pub struct PortalSession {
    conn: Connection,
    handle: OwnedObjectPath,
    pub stream: Stream,
    /// The PipeWire remote; taken by the frame source.
    pub fd: Option<OwnedFd>,
}

impl PortalSession {
    fn notify<B>(&self, method: &str, body: &B) -> Result<(), String>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        self.conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some("org.freedesktop.portal.RemoteDesktop"),
                method,
                body,
            )
            .map(|_| ())
            .map_err(e)
    }
}

impl Drop for PortalSession {
    fn drop(&mut self) {
        close_session(&self.conn, &self.handle);
    }
}

// ------------------------------------------------------------------ frames

pub use crate::frames::RawFrame;

/// Frames of the portal stream. There is no way to read the newest frame
/// without waiting: in Private mode the source holds only drawn frames, and
/// [`FrameSource::wait_frame`] is the one way pixels come out.
pub trait FrameSource {
    fn latest_size(&self) -> Result<Option<[u32; 2]>, String>;
    fn wait_frame(&self, timeout: Duration) -> Result<RawFrame, String>;
}

/// Capture over a portal stream.
pub struct PortalCapture {
    session: Rc<PortalSession>,
    frames: Box<dyn FrameSource>,
    /// Private mode: the app instance the user picked the window for.
    target: Option<TargetBinding>,
    /// Last known valid frame dimensions, so `display_bounds` remains defined
    /// during a resize or after stream termination and `grab` surfaces the real
    /// stream error instead of `"unknown display"`.
    last_size: [u32; 2],
    /// Frame snapshot captured by [`Capture::refresh`] so `display_bounds`,
    /// `windows`, and `grab` all observe the same frame dimensions in one cycle.
    pending: Option<Result<RawFrame, String>>,
}

impl PortalCapture {
    /// Wait for the stream's first valid frame so display dimensions and scale
    /// are known before the session starts.
    pub fn new(
        session: Rc<PortalSession>,
        frames: Box<dyn FrameSource>,
        target: Option<TargetBinding>,
    ) -> Result<Self, String> {
        let first = frames.wait_frame(portal::FIRST_FRAME_TIMEOUT)?;
        Ok(PortalCapture {
            session,
            frames,
            target,
            last_size: [first.width, first.height],
            pending: None,
        })
    }

    fn frame_size(&self) -> [u32; 2] {
        if let Some(Ok(ref f)) = self.pending {
            return [f.width, f.height];
        }
        self.frames.latest_size().ok().flatten().unwrap_or(self.last_size)
    }

    fn bounds_for(&self, size: [u32; 2]) -> Option<[f64; 4]> {
        let b = self.session.stream.bounds(Some(size))?;
        // A window stream is its own display: origin at 0,0.
        Some(if self.target.is_some() {
            [0.0, 0.0, b[2], b[3]]
        } else {
            b
        })
    }

    fn bounds(&self) -> Option<[f64; 4]> {
        self.bounds_for(self.frame_size())
    }
}

impl Capture for PortalCapture {
    fn check_stream(&self) -> Result<(), String> {
        self.frames.latest_size().map(|_| ())
    }

    fn refresh(&mut self) {
        let next = self.frames.wait_frame(portal::REFRESH_FRAME_TIMEOUT);
        if let Ok(ref frame) = next {
            self.last_size = [frame.width, frame.height];
        }
        self.pending = Some(next);
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        let size = self.frame_size();
        let Some(b) = self.bounds_for(size) else {
            return Vec::new();
        };
        let scale = size[0] as f64 / b[2];
        vec![DisplayInfo {
            id: 1,
            width_pt: b[2],
            height_pt: b[3],
            scale,
            origin: [b[0], b[1]],
        }]
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then(|| self.bounds()).flatten()
    }

    fn windows(&self) -> Vec<WindowInfo> {
        match self.target {
            Some(t) => portal::private_window(&self.session.stream, t, Some(self.frame_size())),
            None => Vec::new(),
        }
    }

    fn grab(&mut self, _display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let f = match self.pending.take() {
            Some(res) => res?,
            None => self.frames.wait_frame(portal::REFRESH_FRAME_TIMEOUT)?,
        };
        // Private mode, second check after the frame source's own: never send
        // the picked window while it is undrawn (all black).
        if self.target.is_some() && !pixels::is_drawn(&f.data, f.width, f.height, f.stride) {
            return Err(crate::frames::Skip::Undrawn.explain().into());
        }
        self.last_size = [f.width, f.height];
        let bounds = self.bounds_for([f.width, f.height]).ok_or("unknown stream size")?;
        let rgb = pixels::to_rgb(&f.data, f.width, f.height, f.stride, f.format)?;
        let full = Canvas {
            width: f.width,
            height: f.height,
            rgb,
        };
        // The plan's region in buffer pixels (HiDPI buffers are larger than points).
        let region = [
            plan.region[0] - bounds[0],
            plan.region[1] - bounds[1],
            plan.region[2],
            plan.region[3],
        ];
        let r = pixels::to_canvas(region, [0.0, 0.0, bounds[2], bounds[3]], [f.width, f.height]);
        let mut canvas = Canvas::black(r[2].max(1) as u32, r[3].max(1) as u32);
        canvas.paste(&full.rgb, full.width, full.height, -r[0], -r[1], [0, 0, r[2], r[3]]);
        let owner = match (plan.keep.is_some(), self.target) {
            (false, _) => None,
            // The compositor streams only the picked window.
            (true, Some(t)) if self.session.stream.source_type == Some(portal::SOURCE_WINDOW) => Some(t),
            (true, _) => return Err("Private mode without a window stream".into()),
        };
        let canvas = canvas.fit_width(pixels::frame_width());
        Ok(Frame {
            jpeg: canvas.jpeg(pixels::JPEG_QUALITY)?,
            width: canvas.width,
            height: canvas.height,
            owner,
        })
    }
}

// ------------------------------------------------------------------ drive-mode input

/// RemoteDesktop portal input for drive mode (the user allowed it in the
/// compositor's dialog). Tracks what the agent holds and lets go of it on a
/// stop.
pub struct RemoteInput {
    session: Rc<PortalSession>,
    /// Private mode: the stream is the picked window, so points are already
    /// relative to it.
    private: bool,
    held: Held,
}

impl RemoteInput {
    pub fn new(session: Rc<PortalSession>, private: bool) -> Self {
        RemoteInput {
            session,
            private,
            held: Held::default(),
        }
    }

    fn release_with(&mut self, events_for: fn(&Held) -> Vec<PlannedEvent>) -> Result<Vec<String>, String> {
        let (session, private) = (&self.session, self.private);
        input::release_with(&mut self.held, events_for, |event| send_event(session, private, event))
    }
}

/// Post one planned event through the RemoteDesktop portal.
fn send_event(s: &PortalSession, private: bool, event: &PlannedEvent) -> Result<(), String> {
    let handle = ObjectPath::from(&s.handle);
    let origin = s.stream.origin(private);
    for op in input::ops(std::slice::from_ref(event))? {
        match op {
            Op::Motion { x, y } => s.notify(
                "NotifyPointerMotionAbsolute",
                &(&handle, Options::new(), s.stream.node, x - origin[0], y - origin[1]),
            )?,
            Op::Button { button, press } => s.notify(
                "NotifyPointerButton",
                &(&handle, Options::new(), keysyms::evdev_button(button), press as u32),
            )?,
            Op::Scroll { x_button, count } => {
                let axis: u32 = if x_button >= 6 { 1 } else { 0 };
                let steps = if x_button == 4 || x_button == 6 {
                    -(count as i32)
                } else {
                    count as i32
                };
                s.notify("NotifyPointerAxisDiscrete", &(&handle, Options::new(), axis, steps))?
            }
            Op::Key { keysym, press } => s.notify(
                "NotifyKeyboardKeysym",
                &(&handle, Options::new(), keysym as i32, press as u32),
            )?,
            Op::Sleep { ms } => std::thread::sleep(std::time::Duration::from_millis(ms)),
        }
    }
    Ok(())
}

impl Input for RemoteInput {
    fn name(&self) -> &'static str {
        "portal-remote-desktop"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if mode != Mode::Drive {
            return input::ElementsOnly.post(events, mode, target);
        }
        let (session, private) = (&self.session, self.private);
        input::drive_post(&mut self.held, events, |event| send_event(session, private, event))
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.release_with(Held::release_events)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_with(Held::let_go_events)
    }
}

// ------------------------------------------------------------------ stop shortcut

/// Bind the stop shortcut through the GlobalShortcuts portal and report its
/// activations from a thread: the keys the compositor bound. Fails when the
/// portal backend lacks it or binds no keys.
pub fn start_shortcut_monitor(tx: Sender<monitor::Signal>) -> Result<String, String> {
    const GS: &str = "org.freedesktop.portal.GlobalShortcuts";
    let mut p = Portal::connect()?;
    // An unsandboxed client must name an app id on the bus before it can bind
    // GlobalShortcuts; GNOME refuses with "An app id is required" (public
    // #906). Registering must be the connection's first portal call, and it
    // is best-effort: older portals have no Registry (monitor::bind_error).
    let app_id = monitor::app_id(std::env::var("FREEFALL_APP_ID").ok());
    let registered = p
        .conn
        .call_method(
            Some(DESTINATION),
            OBJECT,
            Some("org.freedesktop.host.portal.Registry"),
            "Register",
            &(app_id.as_str(), Options::new()),
        )
        .map(|_| ())
        .map_err(e);
    let session = p
        .create_session(GS)
        .map_err(|err| monitor::bind_error(err, &app_id, &registered))?;
    let token = p.token();
    let mut o = Options::new();
    o.insert("handle_token", Value::from(token.as_str()));
    let mut props: HashMap<&str, Value> = HashMap::new();
    props.insert("description", Value::from("Stop Freefall (everything it is doing)"));
    props.insert("preferred_trigger", Value::from(monitor::STOP_SHORTCUT_TRIGGER));
    let shortcuts = vec![(monitor::STOP_SHORTCUT_ID, props)];
    let results = p
        .request(
            GS,
            "BindShortcuts",
            &token,
            &(ObjectPath::from(&session), shortcuts, "", o),
        )
        .map_err(|err| monitor::bind_error(err, &app_id, &registered))?;
    // Only a shortcut the compositor bound to real keys can stop the agent.
    let bound = results.get("shortcuts").map(|v| parse_shortcuts(v)).unwrap_or_default();
    let keys = monitor::bound_trigger(&bound).map_err(|err| monitor::bind_error(err, &app_id, &registered))?;
    let proxy = zbus::blocking::proxy::Builder::<zbus::blocking::Proxy>::new(&p.conn)
        .destination(DESTINATION)
        .map_err(e)?
        .path(OBJECT)
        .map_err(e)?
        .interface(GS)
        .map_err(e)?
        .cache_properties(CacheProperties::No)
        .build()
        .map_err(e)?;
    let activated = proxy.receive_signal("Activated").map_err(e)?;
    std::thread::Builder::new()
        .name("freefall-stop-shortcut".into())
        .spawn(move || {
            let _keep = (p, session.clone());
            for msg in activated {
                let Ok((handle, id, _ts, _o)) = msg
                    .body()
                    .deserialize::<(OwnedObjectPath, String, u64, HashMap<String, OwnedValue>)>()
                else {
                    continue;
                };
                if handle != session {
                    continue;
                }
                if let Some(ev) = monitor::shortcut_activated(&id)
                    && tx.send(ev).is_err()
                {
                    return;
                }
            }
        })
        .map_err(|err| format!("shortcut thread: {err}"))?;
    Ok(keys)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn streams(props: HashMap<&'static str, Value<'static>>) -> Vec<Stream> {
        parse_streams(&Value::Value(Box::new(Value::from(vec![(99u32, props)]))))
    }

    #[test]
    fn a_stream_keeps_its_pipewire_serial() {
        let props = HashMap::from([
            ("source_type", Value::from(portal::SOURCE_MONITOR)),
            ("pipewire-serial", Value::from(4242u64)),
        ]);
        let want = Stream {
            node: 99,
            source_type: Some(portal::SOURCE_MONITOR),
            serial: Some(4242),
            ..Default::default()
        };
        assert_eq!(streams(props), vec![want]);
    }

    #[test]
    fn a_stream_without_a_serial_still_parses() {
        let props = HashMap::from([("size", Value::from((1920i32, 1080i32)))]);
        let want = Stream {
            node: 99,
            size: Some([1920, 1080]),
            ..Default::default()
        };
        assert_eq!(streams(props), vec![want]);
    }
}
