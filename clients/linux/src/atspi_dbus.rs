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

    fn do_action(&mut self, o: &ObjRef, preferred: &[&str]) -> Result<(), String> {
        let actions: Vec<(String, String, String)> = self.call(&o.bus, &o.path, ACTION, "GetActions", &())?;
        if actions.is_empty() {
            return Err("bad_command: the element has no action".into());
        }
        // GetActions lists the names in the desktop's language; GetName(i)
        // is the untranslated one that `preferred` holds (#1142).
        let localized: Vec<String> = actions.iter().map(|a| a.0.clone()).collect();
        let untranslated = |i: i32| -> Option<String> { self.call(&o.bus, &o.path, ACTION, "GetName", &(i,)).ok() };
        // Only a known press-like action: the first action of an unknown
        // element could do anything (delete, expand, open a menu).
        let index = press_action_index(actions.len(), &localized, untranslated, preferred)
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
