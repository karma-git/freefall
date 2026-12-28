//! public #3003, #2809, #1966, #2404: Windows reported ok=true while nothing
//! was typed. A dry run said only "ok=true", and "type hello world" never
//! ran: the brain's gate asks before a typed space when it does not know
//! what has focus, and this client never said, so its headless "no" dropped
//! the line. The real Python brain (fake model and decider), fake OS
//! backends, any OS.
//!
//! Runs when FREEFALL_PYTHON points at a Python with the brain installed
//! (`make test-clients` sets it); skipped otherwise.

use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{AxNode, CaptureScope};
use freefall_client_core::protocol::{BrainEvent, Mode};
use freefall_client_core::runner::{DRY_RUN_NOTE, FAKE_TARGET};
use freefall_client_core::session::FOCUS_SETTLE;
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig};

struct Brain(Child);

impl Drop for Brain {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn brain(name: &str) -> Option<(Brain, String)> {
    let Ok(python) = std::env::var("FREEFALL_PYTHON") else {
        eprintln!("skipped: set FREEFALL_PYTHON to a Python with the brain installed");
        return None;
    };
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
    let data = root.join(".scratch").join(format!("fake-brain-typed-{name}"));
    std::fs::create_dir_all(&data).unwrap();
    let mut child = Command::new(python)
        .arg(root.join("clients").join("scripts").join("fake_brain.py"))
        .arg("--data-dir")
        .arg(&data)
        .current_dir(&root)
        // Its own home: the acting lock (~/.freefall) is per user, and
        // these brains run side by side.
        .env("HOME", &data)
        .env("USERPROFILE", &data)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain");
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"))
        .to_string();
    Some((Brain(child), format!("ws://127.0.0.1:{port}/v1/session")))
}

#[test]
fn a_dry_run_result_line_says_nothing_was_typed() {
    let Some((_b, url)) = brain("dry-run") else { return };
    let out = Command::new(env!("CARGO_BIN_EXE_freefall-windows"))
        .args([
            "--fake",
            "--private",
            "Notepad",
            "--brain",
            &url,
            "--text",
            "type hello",
        ])
        .args(["--seconds", "15"])
        .output()
        .unwrap();
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(
        out.status.success(),
        "{stdout}\n{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let result = stdout
        .lines()
        .find(|l| l.starts_with("c_") && l.contains("ok=true"))
        .unwrap_or_else(|| panic!("no result line: {stdout}"));
    assert!(result.ends_with(DRY_RUN_NOTE), "{result}");
    assert!(DRY_RUN_NOTE.starts_with("dry run: nothing was typed"));
}

/// Notepad's editor, focused, or nothing focused.
fn notepad(focused: bool) -> Vec<AxNode> {
    let editor = AxNode {
        role: "field".into(),
        title: Some("Text editor".into()),
        enabled: true,
        focused,
        owner: Some(FAKE_TARGET),
        rect: [10, 40, 700, 400],
        ..Default::default()
    };
    vec![AxNode {
        role: "window".into(),
        title: Some("Untitled - Notepad".into()),
        enabled: true,
        owner: Some(FAKE_TARGET),
        rect: [0, 0, 800, 500],
        children: vec![editor],
        ..Default::default()
    }]
}

/// A Background session on the fake Notepad that asks for `text`: the fake
/// backends, how many commands ran ok, and the session log.
fn background_run(url: &str, focused: bool, text: &str) -> (FakeHandles, usize, Vec<String>) {
    background_runs(url, focused, &[text])
}

/// `background_run` with several requests in a row, each its own task. A
/// task that ran a command is followed by a frame FOCUS_SETTLE later, as the
/// runner's once-a-second frames give, so the brain gets a focus report it
/// counts after a line that may have moved focus.
fn background_runs(url: &str, focused: bool, texts: &[&str]) -> (FakeHandles, usize, Vec<String>) {
    let (backends, h) = fakes::backends(Some(FAKE_TARGET));
    *h.tree.borrow_mut() = notepad(focused);
    let mut cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: FAKE_TARGET,
        name: "Notepad".into(),
    };
    let t = WsTransport::connect(url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, backends);
    c.start(Duration::from_secs(5)).unwrap();
    assert!(c.capture_once().unwrap());
    for text in texts {
        let ran = c.results.len();
        c.send_text(text).unwrap();
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            assert!(Instant::now() < deadline, "the task did not end: {:?}", c.log);
            if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
                && matches!(t.state.as_str(), "done" | "stopped")
            {
                break;
            }
        }
        if c.results.len() > ran {
            std::thread::sleep(FOCUS_SETTLE + Duration::from_millis(200));
            assert!(c.capture_once().unwrap());
        }
    }
    let ok = c.results.iter().filter(|r| r.ok).count();
    let log = c.log.clone();
    (h, ok, log)
}

fn typed(h: &FakeHandles) -> String {
    h.posted
        .borrow()
        .iter()
        .filter_map(|(_, e)| match e {
            PlannedEvent::Unicode { text } => Some(text.clone()),
            _ => None,
        })
        .collect()
}

#[test]
fn a_spaced_type_into_a_focused_edit_control_is_delivered() {
    let Some((_b, url)) = brain("focused") else { return };
    let (h, ok, log) = background_run(&url, true, "type hello world");
    assert_eq!(typed(&h), "hello world", "{log:?}");
    assert_eq!(ok, 1, "{log:?}");
    assert!(!log.iter().any(|l| l.starts_with("confirm")), "nothing asked: {log:?}");
}

#[test]
fn after_a_line_that_moved_focus_a_spaced_type_is_delivered_once_focus_settles() {
    // Found in review: the report read right after `press tab` reaches the
    // brain within 1.2 s of it, which the brain does not count, and an
    // unchanged focus was never sent again, so the next spaced type asked.
    let Some((_b, url)) = brain("settled") else { return };
    let (h, ok, log) = background_runs(&url, true, &["press tab", "type hello world"]);
    assert_eq!(typed(&h), "hello world", "{log:?}");
    assert_eq!(ok, 2, "{log:?}");
    assert!(!log.iter().any(|l| l.starts_with("confirm")), "nothing asked: {log:?}");
}

#[test]
fn with_no_focused_element_the_spaced_type_still_asks_and_nothing_is_typed() {
    // The gate's floor is unchanged: focus unknown asks, and this headless
    // client says no, so nothing is posted.
    let Some((_b, url)) = brain("unfocused") else { return };
    let (h, _, log) = background_run(&url, false, "type hello world");
    assert_eq!(typed(&h), "", "{log:?}");
    assert!(
        log.iter()
            .any(|l| l == "confirm #1 action=type reason=unknown_focus approved=false"),
        "it asked: {log:?}"
    );
}
