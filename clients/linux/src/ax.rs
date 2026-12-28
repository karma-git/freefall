//! The core's `Accessibility` over AT-SPI: read the bound target's tree, and
//! act on its elements without the pointer (Action, Component.GrabFocus,
//! EditableText). Generic over the D-Bus seam so it is tested on any OS.

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{AxNode, ProcessProbe, SECURE_ROLE, TargetBinding};
use freefall_client_core::protocol::AxElement;

use crate::atspi::{self, Listed, PRESS_ACTIONS, Source};

pub struct AtspiAx<S: Source> {
    pub src: S,
    pub(crate) window: Option<atspi::ObjRef>,
    probe: Box<dyn ProcessProbe>,
    /// Objects behind the last tree read (the session re-reads right before acting).
    listed: Vec<Listed>,
    last_target: Option<TargetBinding>,
}

impl<S: Source> AtspiAx<S> {
    fn check(&mut self, target: TargetBinding) -> Result<(), String> {
        if let Some(expected) = &self.window
            && atspi::single_window(&mut self.src, target, self.probe.as_ref())? != *expected
        {
            return Err("private window changed".into());
        }
        Ok(())
    }

    pub fn new(src: S, probe: Box<dyn ProcessProbe>) -> Self {
        AtspiAx {
            src,
            window: None,
            probe,
            listed: Vec::new(),
            last_target: None,
        }
    }
}

impl<S: Source> Accessibility for AtspiAx<S> {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.check(target)?;
        let region = if let Some(window) = &self.window {
            let [x, y, w, h] = self.src.info(window)?.extents.ok_or("no private window geometry")?;
            if w <= 0 || h <= 0 {
                return Err("invalid window geometry".into());
            }
            [x as f64, y as f64, w as f64, h as f64]
        } else {
            region
        };
        let (roots, listed) = atspi::read_tree(&mut self.src, target, self.probe.as_ref(), region, frame)?;
        self.check(target)?;
        self.listed = listed;
        self.last_target = Some(target);
        Ok(roots)
    }

    fn scroll(&mut self, target: TargetBinding, dx: i64, dy: i64) -> Result<(), String> {
        self.check(target)?;
        if self.window.is_none() || self.last_target != Some(target) || (dx == 0) == (dy == 0) {
            return Err("invalid window scroll".into());
        }
        let mut bars = self.listed.iter().filter(|l| {
            l.role == "scrollbar"
                && l.rect[2] > 0
                && l.rect[3] > 0
                && if dy != 0 {
                    l.rect[3] > l.rect[2]
                } else {
                    l.rect[2] > l.rect[3]
                }
        });
        let bar = bars.next().ok_or("no accessible scrollbar")?;
        if bars.next().is_some() {
            return Err("ambiguous scrollbar".into());
        }
        self.src.scroll_value(&bar.obj, if dy != 0 { dy } else { dx })
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.check(target)?;
        if self.last_target != Some(target) || self.probe.start_time(target.pid) != Some(target.start_time) {
            return Err("stale_target".into());
        }
        let rect = [element.x, element.y, element.w, element.h];
        let found = atspi::find(
            &self.listed,
            &element.role,
            element.title.as_ref(),
            element.label.as_ref(),
            rect,
        )
        .ok_or("stale_target")?
        .obj
        .clone();
        if element.role == SECURE_ROLE {
            // A password field: focus only. Its text is never read or set
            // through AT-SPI; the session types keys after the user's yes.
            return match action {
                AxAction::Press | AxAction::Focus => self.src.grab_focus(&found).map(|_| "ax-focus"),
                AxAction::Insert(_) => Err("bad_command: a password field is never typed into by element".into()),
            };
        }
        if let Some(window) = &self.window {
            let info = self.src.info(&found)?;
            if info.secure()
                || atspi::role(&info.role_name).0 != element.role
                || info.name != element.title.as_deref().unwrap_or_default()
                || info.description != element.label.as_deref().unwrap_or_default()
                || (matches!(action, AxAction::Insert(_)) && (element.role != "field" || !info.has("EditableText")))
            {
                return Err("stale_target".into());
            }
            if matches!(action, AxAction::Focus) || (matches!(action, AxAction::Press) && element.role == "field") {
                if !atspi::has_state(&self.src.info(window)?.states, atspi::state::ACTIVE) {
                    return Err("focus requires an active window".into());
                }
                return self.src.grab_focus(&found).map(|_| "ax-focus");
            }
        }
        match action {
            AxAction::Press => self.src.do_action(&found, &PRESS_ACTIONS).map(|_| "ax-press"),
            AxAction::Focus => self.src.grab_focus(&found).map(|_| "ax-focus"),
            AxAction::Insert(text) => self.src.insert_text(&found, text).map(|_| "ax-insert"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::atspi::tests::{Alive, FakeBus, obj};
    use freefall_client_core::privacy::element_table;
    use std::collections::HashMap;

    #[test]
    fn scroll_and_edit_use_only_the_pinned_window() {
        let target = TargetBinding { pid: 10, start_time: 7 };
        let mut ax = AtspiAx::new(FakeBus::fixture(), Box::new(Alive(HashMap::from([(10, 7)]))));
        let window = obj(":1.5", "/w");
        ax.window = Some(window.clone());
        let bar = obj(":1.5", "/bar");
        ax.src
            .add(bar.clone(), "scroll bar", 0, "", [380, 120, 12, 200], vec![], None);
        ax.src.nodes.get_mut(&window).unwrap().1.push(bar.clone());
        let roots = ax.tree(target, [0., 0., 400., 300.], [400, 300]).unwrap();
        let (table, _) = element_table(&roots, target, [400, 300]);
        let name = table.iter().find(|e| e.title.as_deref() == Some("Name")).unwrap();
        assert!(ax.act(target, name, &AxAction::Focus).is_err());
        ax.src.nodes.get_mut(&window).unwrap().0.states[0] |= 1 << atspi::state::ACTIVE;
        ax.act(target, name, &AxAction::Focus).unwrap();
        ax.act(target, name, &AxAction::Insert("hello".into())).unwrap();
        ax.scroll(target, 0, 50).unwrap();
        assert_eq!(ax.src.acted.last(), Some(&("scroll 50".into(), bar)));
        assert!(ax.scroll(target, 1, 1).is_err());
    }

    #[test]
    fn private_actions_require_the_same_single_window() {
        let target = TargetBinding { pid: 10, start_time: 7 };
        let mut ax = AtspiAx::new(FakeBus::fixture(), Box::new(Alive(HashMap::from([(10, 7)]))));
        let window = obj(":1.5", "/w");
        ax.window = Some(window.clone());
        let region = [0., 0., 400., 300.];
        let roots = ax.tree(target, region, [400, 300]).unwrap();
        let (table, _) = element_table(&roots, target, [400, 300]);
        let go = table.iter().find(|e| e.title.as_deref() == Some("Go")).unwrap();
        assert_eq!(ax.act(target, go, &AxAction::Press), Ok("ax-press"));
        assert!(ax.scroll(target, 0, 20).is_err());
        let root = obj(":1.5", "/org/a11y/atspi/accessible/root");
        ax.src.nodes.get_mut(&root).unwrap().1.push(obj(":1.5", "/new"));
        assert!(ax.act(target, go, &AxAction::Press).is_err());
        assert_eq!(ax.src.acted.len(), 1);
        assert!(ax.tree(target, region, [400, 300]).is_err());
        assert_ne!(
            crate::restore::instance_name("boot", target, &window),
            crate::restore::instance_name("boot", TargetBinding { pid: 10, start_time: 8 }, &window)
        );
    }

    #[test]
    fn acts_on_the_listed_object_and_refuses_stale_ones() {
        let target = TargetBinding { pid: 10, start_time: 7 };
        let mut ax = AtspiAx::new(FakeBus::fixture(), Box::new(Alive(HashMap::from([(10, 7)]))));
        let region = [100.0, 100.0, 400.0, 300.0];
        let roots = ax.tree(target, region, [400, 300]).unwrap();
        let (table, _) = element_table(&roots, target, [400, 300]);
        let go = table.iter().find(|e| e.title.as_deref() == Some("Go")).unwrap().clone();
        let name = table
            .iter()
            .find(|e| e.title.as_deref() == Some("Name"))
            .unwrap()
            .clone();
        assert_eq!(ax.act(target, &go, &AxAction::Press), Ok("ax-press"));
        assert_eq!(ax.act(target, &name, &AxAction::Focus), Ok("ax-focus"));
        assert_eq!(ax.act(target, &name, &AxAction::Insert("hi".into())), Ok("ax-insert"));
        assert_eq!(
            ax.src.acted,
            vec![
                ("press".into(), obj(":1.5", "/go")),
                ("focus".into(), obj(":1.5", "/name")),
                ("insert hi".into(), obj(":1.5", "/name"))
            ]
        );
        let mut moved = go.clone();
        moved.x += 5;
        assert_eq!(ax.act(target, &moved, &AxAction::Press), Err("stale_target".into()));
        let other = TargetBinding { pid: 20, start_time: 9 };
        assert_eq!(ax.act(other, &go, &AxAction::Press), Err("stale_target".into()));
        // A password field is listed by role and frame only: focus and
        // press only focus it; it is never typed into through AT-SPI (the
        // session posts keys after the user's yes).
        let pw = table.iter().find(|e| e.role == "password").unwrap().clone();
        assert_eq!((pw.title.as_ref(), pw.value.as_ref()), (None, None));
        ax.src.acted.clear();
        assert_eq!(ax.act(target, &pw, &AxAction::Focus), Ok("ax-focus"));
        assert_eq!(ax.act(target, &pw, &AxAction::Press), Ok("ax-focus"));
        assert!(ax.act(target, &pw, &AxAction::Insert("x".into())).is_err());
        assert_eq!(
            ax.src.acted,
            vec![
                ("focus".into(), obj(":1.5", "/pw")),
                ("focus".into(), obj(":1.5", "/pw"))
            ]
        );
        // The old named row is not there.
        let named = AxElement {
            role: "field".into(),
            title: Some("Password".into()),
            ..pw
        };
        assert_eq!(
            ax.act(target, &named, &AxAction::Insert("x".into())),
            Err("stale_target".into())
        );
    }
}
