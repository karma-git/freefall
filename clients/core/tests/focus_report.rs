//! `client.state` `ax_focus` from the Windows and Linux clients (public
//! #3003, #1966): the brain's gate asked before every typed space because
//! these clients never said what had keyboard focus, and a headless client
//! refused the question, so "type hello world" never ran.

use std::time::Duration;

use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::privacy::{AxNode, CaptureScope, SECURE_ROLE, TargetBinding};
use freefall_client_core::protocol::*;
use freefall_client_core::session::FOCUS_SETTLE;
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const APP: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};

/// Everything the client sent since the last call: (type, data, raw text).
fn sent(brain: &mut MemTransport) -> Vec<(String, Value, String)> {
    let mut out = Vec::new();
    while let Ok(Some(m)) = brain.recv(Duration::from_millis(20)) {
        if let Incoming::Text(t) = m {
            let v: Value = serde_json::from_str(&t).unwrap();
            out.push((v["type"].as_str().unwrap().to_string(), v["data"].clone(), t));
        }
    }
    out
}

fn states(sent: &[(String, Value, String)]) -> Vec<Value> {
    sent.iter()
        .filter(|(k, _, _)| k == ev::CLIENT_STATE)
        .map(|(_, d, _)| d.clone())
        .collect()
}

fn session(private: bool) -> (Client<MemTransport>, MemTransport, FakeHandles) {
    let (client_end, mut brain) = mem_pair();
    let (backends, h) = fakes::backends(private.then_some(APP));
    let mut cfg = ClientConfig::new("freefall-windows/0.2");
    if private {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "Notepad".into(),
        };
    }
    let created = json!({"type": ev::SESSION_CREATED, "id": "e", "session": "s_1", "ts": 0.0,
        "data": {"session": "s_1", "brain": "freefall/0.2"}});
    brain.send_text(created.to_string()).unwrap();
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    sent(&mut brain);
    (c, brain, h)
}

/// Notepad: a window and its editor, which has focus and holds a draft.
fn notepad() -> Vec<AxNode> {
    let editor = AxNode {
        role: "document".into(),
        title: Some("Text editor".into()),
        value: Some("my private draft".into()),
        enabled: true,
        focused: true,
        owner: Some(APP),
        rect: [0, 20, 400, 280],
        ..Default::default()
    };
    vec![AxNode {
        role: "window".into(),
        title: Some("Untitled - Notepad".into()),
        enabled: true,
        owner: Some(APP),
        rect: [0, 0, 400, 300],
        children: vec![editor],
        ..Default::default()
    }]
}

#[test]
fn the_focused_element_reaches_the_brain_by_role_and_name_on_change() {
    let (mut c, mut brain, h) = session(true);
    *h.tree.borrow_mut() = notepad();
    assert!(c.capture_once().unwrap());
    let first = sent(&mut brain);
    let s = states(&first);
    assert_eq!(s.len(), 1, "{first:?}");
    assert_eq!(s[0]["ax_focus"], json!({"role": "document", "title": "Text editor"}));
    assert_eq!(s[0]["held"], json!([]));
    // Before the element table of the same frame. The focus report never
    // carries the value (the element table lists values as before).
    let kinds: Vec<&str> = first.iter().map(|(k, _, _)| k.as_str()).collect();
    assert_eq!(kinds, [ev::FRAME_META, ev::CLIENT_STATE, ev::AX_ELEMENTS]);
    assert!(
        first
            .iter()
            .filter(|(k, _, _)| k == ev::CLIENT_STATE)
            .all(|(_, _, raw)| !raw.contains("my private draft"))
    );

    // The same focus on the next frame: nothing new.
    assert!(c.capture_once().unwrap());
    assert!(states(&sent(&mut brain)).is_empty());

    // A command ran: the next read names it, so the brain knows it is fresh.
    let cmd = json!({"type": ev::COMMANDS, "id": "e", "session": "s_1", "ts": 1.0,
        "data": {"cmds": [{"cmd_id": "c_000000000001", "line": "type \"hello world\"", "frame_seq": 1, "mode": "dry-run"}]}});
    brain.send_text(cmd.to_string()).unwrap();
    c.pump(Duration::from_millis(200)).unwrap();
    sent(&mut brain);
    assert!(c.capture_once().unwrap());
    let s = states(&sent(&mut brain));
    assert_eq!(s.len(), 1);
    assert_eq!(s[0]["ax_focus"]["after_cmd"], json!("c_000000000001"));
    // The brain does not count a report this soon after a line that may have
    // moved focus: once FOCUS_SETTLE has passed, the next frame sends the
    // (fresh) read again, once.
    assert!(c.capture_once().unwrap());
    assert!(states(&sent(&mut brain)).is_empty(), "not again before it settles");
    std::thread::sleep(FOCUS_SETTLE + Duration::from_millis(100));
    assert!(c.capture_once().unwrap());
    let s = states(&sent(&mut brain));
    assert_eq!(s.len(), 1, "sent again once settled");
    assert_eq!(s[0]["ax_focus"]["after_cmd"], json!("c_000000000001"));
    assert!(c.capture_once().unwrap());
    assert!(states(&sent(&mut brain)).is_empty(), "and only once");

    // A password field takes focus: its role only.
    let mut tree = notepad();
    tree[0].children[0].focused = false;
    tree[0].children.push(AxNode {
        role: "field".into(),
        title: Some("Password".into()),
        secure: true,
        focused: true,
        enabled: true,
        owner: Some(APP),
        rect: [10, 40, 200, 20],
        ..Default::default()
    });
    *h.tree.borrow_mut() = tree;
    assert!(c.capture_once().unwrap());
    let s = states(&sent(&mut brain));
    assert_eq!(s[0]["ax_focus"]["role"], json!(SECURE_ROLE));
    assert_eq!(s[0]["ax_focus"]["title"], json!(""));

    // Nothing of the target has focus: a report without ax_focus clears it.
    *h.tree.borrow_mut() = vec![AxNode {
        role: "window".into(),
        owner: Some(APP),
        rect: [0, 0, 400, 300],
        ..Default::default()
    }];
    assert!(c.capture_once().unwrap());
    let s = states(&sent(&mut brain));
    assert_eq!(s.len(), 1);
    assert!(s[0].get("ax_focus").is_none(), "{:?}", s[0]);
}

#[test]
fn another_apps_focus_and_full_screen_sessions_report_nothing() {
    // Another process's focused node inside the target's tree is never read.
    let (mut c, mut brain, h) = session(true);
    let mut tree = notepad();
    tree[0].children[0].focused = false;
    tree[0].children.push(AxNode {
        role: "button".into(),
        title: Some("Send".into()),
        focused: true,
        owner: Some(TargetBinding { pid: 7, start_time: 5 }),
        rect: [0, 0, 10, 10],
        ..Default::default()
    });
    *h.tree.borrow_mut() = tree;
    assert!(c.capture_once().unwrap());
    let out = sent(&mut brain);
    assert!(states(&out).is_empty(), "{out:?}");
    assert!(out.iter().all(|(_, _, raw)| !raw.contains("Send")));

    // Full screen binds no app: no tree is read and no focus is sent.
    let (mut c, mut brain, h) = session(false);
    *h.tree.borrow_mut() = notepad();
    assert!(c.capture_once().unwrap());
    assert!(states(&sent(&mut brain)).is_empty());
    assert!(h.ax_reads.borrow().is_empty());
}
