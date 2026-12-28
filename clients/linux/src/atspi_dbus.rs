//! The AT-SPI bus over zbus (Linux only): the registry's applications, the
//! pid behind each connection, and per-object Accessible, Component, Text,
//! Action and EditableText calls. The walk rules live in `atspi`.
//!
//! Never run on real Linux by its author: cross-checked from macOS; the Xvfb
//! end-to-end test exercises it against at-spi2-core and a GTK app.

use std::time::Duration;

use serde::Serialize;
use serde::de::DeserializeOwned;
use zbus::blocking::Connection;
use zbus::zvariant::{DynamicType, OwnedObjectPath, OwnedValue, Type, Value};

use crate::atspi::{NodeInfo, ObjRef, Source, press_action_index};

const REGISTRY: &str = "org.a11y.atspi.Registry";
const ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE: &str = "org.a11y.atspi.Accessible";
const COMPONENT: &str = "org.a11y.atspi.Component";
const TEXT: &str = "org.a11y.atspi.Text";
const EDITABLE: &str = "org.a11y.atspi.EditableText";
const ACTION: &str = "org.a11y.atspi.Action";
/// ATSPI_COORD_TYPE_SCREEN.
const COORD_SCREEN: u32 = 0;
/// A busy application must not stall the client.
const CALL_TIMEOUT: Duration = Duration::from_millis(1500);

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("at-spi: {err}")
}

pub struct DbusSource {
    conn: Connection,
}

impl DbusSource {
    /// Connect to the accessibility bus (its address comes from the session
    /// bus), turning toolkit accessibility on for apps that wait for it.
    pub fn connect() -> Result<DbusSource, String> {
        Self::open_bus(true)
    }

    /// Full-screen prompts must not change the desktop accessibility setting.
    pub(crate) fn for_confirmation() -> Result<DbusSource, String> {
        Self::open_bus(false)
    }

    fn open_bus(enable: bool) -> Result<DbusSource, String> {
        let session = zbus::blocking::connection::Builder::session()
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        // org.a11y.Status.IsEnabled = true: GTK4 and Qt only expose their
        // trees once an assistive technology is announced. Best effort.
        if enable {
            let _ = session.call_method(
                Some("org.a11y.Bus"),
                "/org/a11y/bus",
                Some("org.freedesktop.DBus.Properties"),
                "Set",
                &("org.a11y.Status", "IsEnabled", Value::from(true)),
            );
        }
        let address: String = session
            .call_method(
                Some("org.a11y.Bus"),
                "/org/a11y/bus",
                Some("org.a11y.Bus"),
                "GetAddress",
                &(),
            )
            .map_err(e)?
            .body()
            .deserialize()
            .map_err(e)?;
        let conn = zbus::blocking::connection::Builder::address(address.as_str())
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        Ok(DbusSource { conn })
    }

    fn call<B, R>(&self, dest: &str, path: &str, iface: &str, method: &str, body: &B) -> Result<R, String>
    where
        B: Serialize + DynamicType,
        R: DeserializeOwned + Type,
    {
        self.conn
            .call_method(Some(dest), path, Some(iface), method, body)
            .map_err(e)?
            .body()
            .deserialize::<R>()
            .map_err(e)
    }

    fn prop<T>(&self, dest: &str, path: &str, iface: &str, name: &str) -> Result<T, String>
    where
        T: TryFrom<OwnedValue>,
        T::Error: std::fmt::Display,
    {
        let v: OwnedValue = self.call(dest, path, "org.freedesktop.DBus.Properties", "Get", &(iface, name))?;
        T::try_from(v).map_err(e)
    }

    /// Application names for `--private`, with each application's pid.
    pub fn app_names(&mut self) -> Vec<(u32, String)> {
        let mut out = Vec::new();
        for app in self.apps().unwrap_or_default() {
            if let (Some(pid), Some(name)) = (
                self.pid(&app.bus),
                self.prop::<String>(&app.bus, &app.path, ACCESSIBLE, "Name").ok(),
            ) {
                out.push((pid, name));
            }
        }
        out
    }
}

impl Source for DbusSource {
    fn apps(&mut self) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(REGISTRY, ROOT, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn pid(&mut self, bus: &str) -> Option<u32> {
        self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            &(bus,),
        )
        .ok()
    }

    fn info(&mut self, o: &ObjRef) -> Result<NodeInfo, String> {
        let (b, p) = (o.bus.as_str(), o.path.as_str());
        let interfaces: Vec<String> = self.call(b, p, ACCESSIBLE, "GetInterfaces", &())?;
        let extents = if interfaces.iter().any(|i| i == COMPONENT) {
            self.call::<_, (i32, i32, i32, i32)>(b, p, COMPONENT, "GetExtents", &(COORD_SCREEN,))
                .ok()
                .map(|(x, y, w, h)| [x, y, w, h])
        } else {
            None
        };
        Ok(NodeInfo {
            role: self.call(b, p, ACCESSIBLE, "GetRole", &())?,
            role_name: self.call(b, p, ACCESSIBLE, "GetRoleName", &())?,
            name: self.prop(b, p, ACCESSIBLE, "Name").unwrap_or_default(),
            description: self.prop(b, p, ACCESSIBLE, "Description").unwrap_or_default(),
            states: self.call(b, p, ACCESSIBLE, "GetState", &())?,
            interfaces,
            extents,
        })
    }

    fn children(&mut self, o: &ObjRef) -> Result<Vec<ObjRef>, String> {
        let kids: Vec<(String, OwnedObjectPath)> = self.call(&o.bus, &o.path, ACCESSIBLE, "GetChildren", &())?;
        Ok(kids
            .into_iter()
            .map(|(bus, path)| ObjRef {
                bus,
                path: path.as_str().to_string(),
            })
            .collect())
    }

    fn text(&mut self, o: &ObjRef, max: i32) -> Option<String> {
        self.call(&o.bus, &o.path, TEXT, "GetText", &(0i32, max)).ok()
    }

    fn scroll_value(&mut self, o: &ObjRef, delta: i64) -> Result<(), String> {
        const VALUE: &str = "org.a11y.atspi.Value";
        let info = self.info(o)?;
        if info.role_name != "scroll bar" || !info.has("Value") {
            return Err("stale scrollbar".into());
        }
        let get = |name| self.prop::<f64>(&o.bus, &o.path, VALUE, name);
        let (lo, hi, now) = (get("MinimumValue")?, get("MaximumValue")?, get("CurrentValue")?);
        if ![lo, hi, now].iter().all(|n| n.is_finite()) || lo >= hi {
            return Err("invalid scroll range".into());
        }
        let next = (now + delta as f64).clamp(lo, hi);
        self.call(
            &o.bus,
            &o.path,
            "org.freedesktop.DBus.Properties",
            "Set",
            &(VALUE, "CurrentValue", Value::from(next)),
        )
    }

    fn do_action(&mut self, o: &ObjRef, preferred: &[&str]) -> Result<(), String> {
        // The count and one name at a time, never GetActions: Ubuntu 22.04's
        // at-spi2-atk aborts the application on it (press_action_index).
        let count: i32 = self.prop(&o.bus, &o.path, ACTION, "NActions")?;
        if count <= 0 {
            return Err("bad_command: the element has no action".into());
        }
        // GetName(i) is the untranslated name `preferred` holds (#1142);
        // GetLocalizedName(i), in the desktop's language, only when it fails.
        let untranslated = |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetName", &(i,)).ok() };
        let localized =
            |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetLocalizedName", &(i,)).ok() };
        // Only a known press-like action: the first action of an unknown
        // element could do anything (delete, expand, open a menu).
        let index = press_action_index(count as usize, untranslated, localized, preferred)
            .ok_or("bad_command: the element has no press action (click, press, activate, toggle, jump or open)")?;
        let ok: bool = self.call(&o.bus, &o.path, ACTION, "DoAction", &(index,))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the action was refused".into())
        }
    }

    fn grab_focus(&mut self, o: &ObjRef) -> Result<(), String> {
        let ok: bool = self.call(&o.bus, &o.path, COMPONENT, "GrabFocus", &())?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: focus was refused".into())
        }
    }

    fn insert_text(&mut self, o: &ObjRef, text: &str) -> Result<(), String> {
        let caret: i32 = self.prop(&o.bus, &o.path, TEXT, "CaretOffset").unwrap_or(-1);
        let position = if caret >= 0 {
            caret
        } else {
            self.prop(&o.bus, &o.path, TEXT, "CharacterCount").unwrap_or(0)
        };
        let length = text.chars().count() as i32;
        let ok: bool = self.call(&o.bus, &o.path, EDITABLE, "InsertText", &(position, text, length))?;
        if ok {
            Ok(())
        } else {
            Err("bad_command: the field refused the text".into())
        }
    }
}

/// Identity on one live bus. No text, labels, descriptions or values.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Focus {
    window: ObjRef,
    object: ObjRef,
    role: u32,
}

impl DbusSource {
    // Chromium can leave ACTIVE unset until an accessibility client registers
    // interest. Request no properties. The registry drops this subscription
    // when the short-lived confirmation connection disconnects.
    pub(crate) fn watch_focus(&self) -> bool {
        self.call::<_, ()>(
            REGISTRY,
            "/org/a11y/atspi/registry",
            REGISTRY,
            "RegisterEvent",
            &("object:state-changed:focused", Vec::<&str>::new(), ""),
        )
        .is_ok()
    }

    fn states(&self, obj: &ObjRef) -> Result<Vec<u32>, &'static str> {
        self.call(&obj.bus, &obj.path, ACCESSIBLE, "GetState", &())
            .map_err(|_| "AT-SPI state unavailable")
    }

    fn accessible_children(&mut self, obj: &ObjRef) -> Result<Vec<ObjRef>, &'static str> {
        let children = self.children(obj).map_err(|_| "AT-SPI children unavailable")?;
        if children.iter().any(|child| child.path == "/org/a11y/atspi/null") {
            return Err("incomplete tree; enable browser accessibility");
        }
        Ok(children)
    }

    pub(crate) fn focus(&mut self) -> Result<Focus, &'static str> {
        use crate::atspi::{has_state, state};
        const ACTIVE: u32 = 1;
        let deadline = std::time::Instant::now() + Duration::from_secs(3);
        let mut active = None;
        for app in self.apps().map_err(|_| "AT-SPI registry unavailable")? {
            for window in self.accessible_children(&app)? {
                if std::time::Instant::now() >= deadline {
                    return Err("window lookup timed out");
                }
                if has_state(&self.states(&window)?, ACTIVE) && active.replace(window).is_some() {
                    return Err("multiple active windows");
                }
            }
        }
        let window = active.ok_or(NO_WINDOW)?;
        let mut stack = vec![window.clone()];
        let mut seen = std::collections::HashSet::new();
        let mut focused = None;
        while let Some(obj) = stack.pop() {
            if seen.len() >= 4096 || std::time::Instant::now() >= deadline {
                return Err("focus lookup limit; try a simpler window");
            }
            if !seen.insert(obj.clone()) {
                continue;
            }
            let states = self.states(&obj)?;
            if has_state(&states, state::FOCUSED) && focused.replace(obj.clone()).is_some() {
                return Err("multiple focused objects");
            }
            stack.extend(self.accessible_children(&obj)?);
        }
        let object = focused.ok_or("no focused object; focus the intended control")?;
        let role = self.focus_role(&object)?;
        let focus = Focus { window, object, role };
        self.check_focus(&focus)?;
        Ok(focus)
    }

    fn focus_role(&self, obj: &ObjRef) -> Result<u32, &'static str> {
        self.call(&obj.bus, &obj.path, ACCESSIBLE, "GetRole", &())
            .map_err(|_| "target role unavailable")
    }

    pub(crate) fn check_focus(&self, focus: &Focus) -> Result<(), &'static str> {
        use crate::atspi::{has_state, state};
        if self.focus_role(&focus.object)? != focus.role {
            return Err("target role changed");
        }
        if !has_state(&self.states(&focus.window)?, 1) {
            return Err(INACTIVE);
        }
        if !has_state(&self.states(&focus.object)?, state::FOCUSED) {
            return Err(UNFOCUSED);
        }
        Ok(())
    }
}

pub(crate) const NO_WINDOW: &str = "no active window; check app accessibility";
pub(crate) const INACTIVE: &str = "original window inactive";
pub(crate) const UNFOCUSED: &str = "original control unfocused";

// No GetText, Value or application names. Name and description are inspected
// locally only after verifying a non-password HTML input.
use freefall_client_core::edits::Field;

fn semantic_input(field: Field, kind: &str, role: Option<&str>) -> bool {
    match field {
        Field::Search => matches!(
            (kind, role),
            ("search", None | Some("searchbox")) | ("text", Some("searchbox"))
        ),
        Field::Draft => kind == "text" && role.is_none(),
    }
}

fn named_input(field: Field, name: &str) -> bool {
    let name = name.to_lowercase();
    match field {
        Field::Search => {
            matches!(
                name.as_str(),
                "search"
                    | "search videos"
                    | "search games"
                    | "search channels"
                    | "search music"
                    | "search youtube"
                    | "поиск"
                    | "поиск видео"
                    | "поиск игр"
                    | "поиск каналов"
                    | "поиск музыки"
            )
        }
        Field::Draft => {
            matches!(
                name.as_str(),
                "draft playlist title"
                    | "playlist draft title"
                    | "draft playlist name"
                    | "playlist title (draft)"
                    | "название черновика плейлиста"
                    | "название плейлиста (черновик)"
            )
        }
    }
}

fn search_entry(role: u32, states: &[u32], attrs: &std::collections::HashMap<String, String>) -> bool {
    use crate::atspi::{has_state, state};
    // AtspiStateType additions to the shared state constants.
    let required = [
        7, /* editable */
        state::ENABLED,
        11, /* focusable */
        state::FOCUSED,
        state::SENSITIVE,
        state::SHOWING,
        26, /* single line */
        state::VISIBLE,
    ];
    let excluded = [6, 16, 17, 43]; // defunct, modal, multi-line, read-only
    role == 79
        && required.iter().all(|&bit| has_state(states, bit))
        && !excluded.iter().any(|&bit| has_state(states, bit))
        && attrs.get("tag").is_some_and(|s| s == "input")
        && attrs
            .get("text-input-type")
            .is_some_and(|s| matches!(s.as_str(), "search" | "text"))
        && attrs.get("explicit-name").is_some_and(|s| s == "true")
        && attrs.get("name-from").is_some_and(|s| s == "attribute")
        && attrs.keys().all(|k| {
            matches!(
                k.as_str(),
                "xml-roles"
                    | "tag"
                    | "text-input-type"
                    | "text-model"
                    | "text-align"
                    | "explicit-name"
                    | "name-from"
                    | "display"
            )
        })
}

impl DbusSource {
    fn search_field(
        &self,
        f: &Focus,
        offset: usize,
        field: Field,
    ) -> Option<(String, std::collections::HashMap<String, String>)> {
        let o = &f.object;
        let (b, p) = (&o.bus, &o.path);
        if b != &f.window.bus || !b.starts_with(':') || self.focus_role(o).ok()? != 79 {
            return None;
        }
        let attrs = self.call(b, p, ACCESSIBLE, "GetAttributes", &()).ok()?;
        if !search_entry(f.role, &self.states(o).ok()?, &attrs) {
            return None;
        }
        if !semantic_input(
            field,
            &attrs["text-input-type"],
            attrs.get("xml-roles").map(String::as_str),
        ) {
            return None;
        }
        let name = self.prop::<String>(b, p, ACCESSIBLE, "Name").ok()?;
        if !named_input(field, &name) || !self.prop::<String>(b, p, ACCESSIBLE, "Description").ok()?.is_empty() {
            return None;
        }
        // Require an ordinary web document in a frame. Reject dialogs,
        // embedded apps, ambiguous ancestry and cross-connection references.
        let mut current = o.clone();
        let mut document = false;
        for _ in 0..32 {
            let (bus, path): (String, OwnedObjectPath) = self.prop(b, &current.path, ACCESSIBLE, "Parent").ok()?;
            if bus != *b {
                return None;
            }
            current = ObjRef {
                bus,
                path: path.to_string(),
            };
            match self.focus_role(&current).ok()? {
                23 if current == f.window && document => break,
                95 if !document => document = true,
                39 | 85 => (),
                _ => return None,
            }
        }
        if current != f.window || !document {
            return None;
        }
        let until = std::time::Instant::now() + Duration::from_millis(100);
        loop {
            let count = self.prop::<i32>(b, p, TEXT, "CharacterCount").ok()?;
            if count == offset as i32 {
                break;
            }
            if offset == 0 || count != offset as i32 - 1 || std::time::Instant::now() >= until {
                return None;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        // The renderer can change type while the previous key is in flight.
        if self
            .call::<_, std::collections::HashMap<String, String>>(b, p, ACCESSIBLE, "GetAttributes", &())
            .ok()?
            != attrs
            || !search_entry(f.role, &self.states(o).ok()?, &attrs)
        {
            return None;
        }
        if self.prop::<String>(b, p, ACCESSIBLE, "Name").ok()? != name
            || !self.prop::<String>(b, p, ACCESSIBLE, "Description").ok()?.is_empty()
        {
            return None;
        }
        self.check_focus(f).ok()?;
        Some((name, attrs))
    }
}

pub(crate) fn pin_search(field: Field) -> Option<freefall_client_core::session::SearchCheck> {
    use std::time::Instant;
    let mut bus = DbusSource::for_confirmation().ok()?;
    if !bus.watch_focus() {
        return None;
    }
    let until = Instant::now() + Duration::from_millis(750);
    let focus = loop {
        match bus.focus() {
            Err(NO_WINDOW) if Instant::now() < until => std::thread::sleep(Duration::from_millis(50)),
            r => break r.ok()?,
        }
    };
    let name = bus.search_field(&focus, 0, field)?;
    let deadline = Instant::now() + Duration::from_secs(8);
    Some(Box::new(move |offset| {
        (offset != 0 || bus.focus().as_ref() == Ok(&focus))
            && bus.search_field(&focus, offset, field).as_ref() == Some(&name)
            && Instant::now() < deadline
    }))
}

#[cfg(test)]
mod search_tests {
    use super::*;
    #[test]
    fn reject_ambiguous_targets() {
        assert!(semantic_input(Field::Search, "text", Some("searchbox")));
        assert!(!semantic_input(Field::Search, "text", None));
        assert!(!semantic_input(Field::Draft, "text", Some("searchbox")));
        assert!(!semantic_input(Field::Search, "search", Some("combobox")));
        assert!(!semantic_input(Field::Search, "password", Some("searchbox")));
        for label in [
            "Message Search",
            "Search code",
            "Title",
            "Playlist title",
            "Publish",
            "Поиск пароля",
        ] {
            assert!(!named_input(Field::Search, label));
            assert!(!named_input(Field::Draft, label));
        }
    }

    #[test]
    fn only_editable_single_line_search() {
        let mut attrs = std::collections::HashMap::from([
            ("tag".into(), "input".into()),
            ("text-input-type".into(), "search".into()),
            ("explicit-name".into(), "true".into()),
            ("name-from".into(), "attribute".into()),
        ]);
        let states = [[7, 8, 11, 12, 24, 25, 26, 30].iter().fold(0, |mask, i| mask | (1 << i))];
        assert!(search_entry(79, &states, &attrs));
        assert!(!search_entry(40, &states, &attrs));
        assert!(!search_entry(79, &[], &attrs));
        for kind in ["password", "", "number"] {
            attrs.insert("text-input-type".into(), kind.into());
            assert!(!search_entry(79, &states, &attrs));
        }
    }
    #[test]
    #[ignore = "only with an isolated empty HTML search fixture"]
    fn isolated_search() {
        use crate::x11::{X11, XTestInput};
        use freefall_client_core::{
            Client, ClientConfig, fakes,
            protocol::Mode,
            transport::{Transport, mem_pair},
        };
        use serde_json::json;

        // Explicit opt-in in addition to --ignored: this sends real XTest
        // events. Use only a separate Xvfb server, bus and disposable profile.
        assert_eq!(std::env::var("FREEFALL_ISOLATED_XVFB").as_deref(), Ok("search-fixture"));
        let (client, mut brain) = mem_pair();
        let (mut backends, _) = fakes::backends(None);
        backends.input = Box::new(XTestInput::new(X11::connect().unwrap()).unwrap());
        let mut cfg = ClientConfig::new("freefall-linux/test");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, client, backends);
        let mut send = |kind: &str, data: serde_json::Value| {
            brain
                .send_text(json!({"type":kind,"session":"s","ts":1.0,"id":"b","data":data}).to_string())
                .unwrap();
        };
        send("session.created", json!({"session":"s","brain":"test"}));
        let t = Duration::from_secs(2);
        c.start(t).unwrap();
        c.cfg.owner_token = Some("test".into());
        c.search_probe = Some(pin_search);
        let task = std::env::var("FIXTURE_TASK").unwrap_or_else(|_| r#"search "weather today""#.into());
        c.send_text(&task).unwrap();
        c.capture_once().unwrap();
        for (i, value) in std::env::var("FIXTURE_VALUES")
            .unwrap_or_else(|_| "weather today".into())
            .split(';')
            .enumerate()
        {
            let key = format!("search_fixture{i}");
            send("ax.query", json!({"query_id":key}));
            c.pump(t).unwrap();
            send(
                "computer.commands",
                json!({"cmds":[{"cmd_id":format!("c{i}"),"frame_seq":1,"mode":"drive","line":format!("type {}", json!(value)),"search_query":key}]}),
            );
            c.pump(t).unwrap();
            let block = std::env::var_os("EXPECT_BLOCK").is_some();
            assert_eq!(c.results[i].ok, !block, "{:?}", c.results[i].error);
            std::thread::sleep(Duration::from_millis(500));
        }
    }
}
