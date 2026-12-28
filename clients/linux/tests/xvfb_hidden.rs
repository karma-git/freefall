//! Public #3401 on the real Linux backends: Xvfb, a window manager (openbox)
//! and the GTK fixture shared with `--private`. The user minimizes the
//! window, then moves it to another desktop: the client says it holds frames
//! on the first capture that finds no window, and clears that before the
//! next frame once the window is back.
//!
//! Run with Xvfb, openbox and the fixture started, and FREEFALL_LINUX_E2E_WM=1
//! and FREEFALL_FIXTURE_STATUS set. Skipped otherwise, and compiled only on Linux. The brain is a script in
//! memory: nothing leaves this process, and only Xvfb is captured.

#![cfg(target_os = "linux")]

use std::process::Command;
use std::time::{Duration, Instant};

use freefall_client_core::privacy::{CaptureScope, ProcessProbe, TargetBinding};
use freefall_client_core::protocol::Mode;
use freefall_client_core::session::WINDOW_AWAY;
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use freefall_linux::proc::ProcProbe;
use serde_json::{Value, json};

fn enabled() -> bool {
    if std::env::var("FREEFALL_LINUX_E2E_WM").as_deref() == Ok("1") {
        return true;
    }
    eprintln!("skipped: start Xvfb, openbox and the fixture, then set FREEFALL_LINUX_E2E_WM=1");
    false
}

fn target() -> TargetBinding {
    let path = std::env::var("FREEFALL_FIXTURE_STATUS").expect("FREEFALL_FIXTURE_STATUS not set");
    let status: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let pid = status["pid"].as_u64().unwrap() as u32;
    TargetBinding {
        pid,
        start_time: ProcProbe.start_time(pid).expect("fixture is running"),
    }
}

fn xdotool(args: &[&str]) {
    let st = Command::new("xdotool").args(args).status().expect("xdotool installed");
    assert!(st.success(), "xdotool {args:?}");
}

/// The fixture's X window id, by its title.
fn window() -> String {
    let out = Command::new("xdotool")
        .args(["search", "--name", "^Freefall Fixture freefall-fixture$"])
        .output()
        .expect("xdotool installed");
    let ids = String::from_utf8(out.stdout).unwrap();
    ids.lines().next().expect("the fixture window").trim().to_string()
}

/// Every event the client sent until it went quiet, frames as "media".
fn drain(brain: &mut MemTransport) -> Vec<(String, Value)> {
    std::iter::from_fn(|| match brain.recv(Duration::from_millis(100)).unwrap()? {
        Incoming::Text(t) => {
            let v: Value = serde_json::from_str(&t).unwrap();
            Some((v["type"].as_str().unwrap().to_string(), v["data"].clone()))
        }
        Incoming::Binary(_) => Some(("media".into(), Value::Null)),
        Incoming::Closed => None,
    })
    .collect()
}

/// Capture until `done` says the events sent so far are enough (the window
/// manager and the Damage repaint take a moment).
fn capture_until(
    c: &mut Client<MemTransport>,
    brain: &mut MemTransport,
    what: &str,
    done: impl Fn(&[(String, Value)]) -> bool,
) -> Vec<(String, Value)> {
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut sent = Vec::new();
    while Instant::now() < deadline {
        c.capture_once().unwrap();
        sent.extend(drain(brain));
        if done(&sent) {
            return sent;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    panic!("timed out waiting for {what}: {sent:?}");
}

fn holds(e: &(String, Value)) -> bool {
    e.0 == "client.state" && e.1.get("frames_held").is_some()
}

/// Away, then back: the hold goes out once, and its clear before the next frame.
fn away_and_back(c: &mut Client<MemTransport>, brain: &mut MemTransport, away: &[&str], back: &[&str], how: &str) {
    xdotool(away);
    let sent = capture_until(c, brain, &format!("the hold ({how})"), |s| s.iter().any(holds));
    let i = sent.iter().position(holds).unwrap();
    assert_eq!(sent[i].1["frames_held"], WINDOW_AWAY, "{how}");
    assert!(sent[i].1["frames_held_since"].is_number(), "{how}");
    let _: freefall_client_core::protocol::brain::ClientState = serde_json::from_value(sent[i].1.clone()).unwrap();
    assert!(
        !sent[i..].iter().any(|e| e.0 == "media"),
        "no frame while away ({how}): {sent:?}"
    );
    // Still away: nothing more, the report is not repeated.
    std::thread::sleep(Duration::from_millis(300));
    assert!(!c.capture_once().unwrap(), "{how}");
    assert!(drain(brain).is_empty(), "{how}");

    xdotool(back);
    let sent = capture_until(c, brain, &format!("a frame after {how}"), |s| {
        s.iter().any(|e| e.0 == "media")
    });
    let frame = sent.iter().position(|e| e.0 == "media").unwrap();
    let clear = sent
        .iter()
        .position(|e| e.0 == "client.state" && e.1.get("frames_held").is_none())
        .unwrap_or_else(|| panic!("no clear after {how}: {sent:?}"));
    assert!(clear < frame, "the clear goes out before the frame ({how}): {sent:?}");
    assert!(!sent.iter().any(holds), "{how}: {sent:?}");
}

#[test]
fn a_minimized_or_moved_window_is_reported_as_a_frame_hold() {
    if !enabled() {
        return;
    }
    let target = target();
    let real = freefall_linux::real_backends(Mode::Background, Some("freefall-fixture")).unwrap();
    assert_eq!(real.target, Some(target), "--private resolved to the fixture");
    let (client_end, mut brain) = mem_pair();
    let created = json!({"type": "session.created", "id": "evt_b", "session": "s_1", "ts": 1.0,
        "data": {"session": "s_1", "brain": "test"}});
    brain.send_text(created.to_string()).unwrap();
    let mut cfg = ClientConfig::new(freefall_linux::CLIENT_NAME);
    cfg.mode = Mode::Background;
    cfg.platform = Some("linux".into());
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: "freefall-fixture".into(),
    };
    let mut c = Client::new(cfg, client_end, real.backends);
    c.start(Duration::from_secs(5)).unwrap();
    let first = capture_until(&mut c, &mut brain, "the first frame", |s| {
        s.iter().any(|e| e.0 == "media")
    });
    assert!(!first.iter().any(holds), "{first:?}");

    let id = window();
    away_and_back(
        &mut c,
        &mut brain,
        &["windowminimize", &id],
        &["windowactivate", "--sync", &id],
        "minimized",
    );
    away_and_back(
        &mut c,
        &mut brain,
        &["set_desktop_for_window", &id, "1"],
        &["set_desktop_for_window", &id, "0"],
        "another desktop",
    );
}
