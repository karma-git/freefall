//! No TTY: a local, single-action prompt. Never pass the wire summary to GTK,
//! the process list or a shell. The same accessibility bus must stay alive.
use crate::atspi_dbus::{DbusSource, INACTIVE, NO_WINDOW, UNFOCUSED};
use freefall_client_core::{protocol::ConfirmRequest, session::FocusCheck};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const FAILED: &str = "Zenity unavailable; check desktop session";
const CANCEL: &str = "stopped or disconnected";
const TIMEOUT: &str = "confirmation timed out";

use freefall_client_core::session::confirmation_action as action;

fn description(summary: &str) -> &'static str {
    match action(summary) {
        "type" => "Ввести текст. Поле может быть паролем или его безопасность не установлена. Содержимое скрыто.",
        "press" | "hold" => "Нажать клавишу или элемент интерфейса. Это может отправить данные формы.",
        "click" | "double" | "drag" | "scroll" => "Выполнить действие мышью. Оно может изменить данные.",
        "open" => "Открыть приложение или ссылку. Адрес скрыт.",
        _ => "Выполнить действие, для которого требуется ваше согласие. Подробности скрыты.",
    }
}

// Upstream asks once about the task before an unnamed click. Never
// present that as approval for just one click, or render arbitrary prose.
fn task_prompt(summary: &str) -> Option<&'static str> {
    let (_, reason) = summary.split_once(" (This task will ")?;
    let (kind, _) = reason.split_once(". Allow Freefall to do it?)")?;
    Some(match kind {
        "send a message" => "Разрешить отправку сообщения в рамках этой задачи?",
        "send a reply" => "Разрешить отправку ответа в рамках этой задачи?",
        "forward a message" => "Разрешить пересылку сообщения в рамках этой задачи?",
        "submit a form" => "Разрешить отправку формы в рамках этой задачи?",
        "post it" => "Разрешить публикацию в рамках этой задачи?",
        "make a booking" => "Разрешить бронирование в рамках этой задачи?",
        _ => return None,
    })
}

fn dialog(request: &ConfirmRequest, deadline: Instant, stopped: &mut dyn FnMut() -> bool) -> Result<(), &'static str> {
    let prompt = if request.reason_code.as_deref() == Some("task_commit") {
        task_prompt(&request.summary)
            .ok_or("unrecognized task confirmation")?
            .to_owned()
    } else {
        format!("{}\n\nРазрешить только это действие?", description(&request.summary))
    };
    question(&prompt, deadline, stopped)
}

pub(crate) fn window_gate(pid: u32, count: usize, seconds: u64) -> freefall_client_core::consent::Gate {
    freefall_client_core::consent::Gate::session(Box::new(move |recipients, idle| {
        if recipients.len() > 1024 || recipients.chars().any(|c| c.is_control() || !c.is_ascii()) {
            return Some("no".into());
        }
        let prompt = format!(
            "Allow {count} request(s) for up to {seconds}s in the single window of PID {pid}?\nContinue only if the portal shares that exact window. Routine element presses, focus, edits and scrolling can run without further prompts. Sensitive actions can still prompt or be blocked. Stop with freefall-linux stop.\n\nShare the selected window, task text and accessibility data with {recipients}?"
        );
        let allowed = question(&prompt, Instant::now() + Duration::from_secs(60), &mut || {
            idle();
            false
        })
        .is_ok();
        Some(if allowed { "yes" } else { "no" }.into())
    }))
}

fn question(prompt: &str, deadline: Instant, stopped: &mut dyn FnMut() -> bool) -> Result<(), &'static str> {
    if stopped() {
        return Err(CANCEL);
    }
    if Instant::now() >= deadline {
        return Err(TIMEOUT);
    }
    // Only desktop and locale settings. In particular, do not hand the GUI
    // helper the owner token, provider keys or the launcher's environment.
    if !["DISPLAY", "WAYLAND_DISPLAY"]
        .iter()
        .any(|key| std::env::var_os(key).is_some_and(|s| !s.is_empty()))
    {
        return Err("no desktop display");
    }
    let mut command = Command::new("/usr/bin/zenity");
    command.env_clear().env("PATH", "/usr/bin:/bin");
    for name in [
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "DISPLAY",
        "XAUTHORITY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_TYPE",
        "XDG_DATA_DIRS",
        "DBUS_SESSION_BUS_ADDRESS",
        "GDK_BACKEND",
    ] {
        if let Some(value) = std::env::var_os(name) {
            command.env(name, value);
        }
    }
    let mut child = command
        .args([
            "--question",
            "--no-markup",
            "--default-cancel",
            "--title=Freefall",
            "--ok-label=Разрешить",
            "--cancel-label=Отклонить",
        ])
        .arg(format!("--text={prompt}"))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| FAILED)?;
    loop {
        let stop = stopped();
        if stop || Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err(if stop { CANCEL } else { TIMEOUT });
        }
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) if status.code() == Some(1) => {
                return Err("Zenity exit 1; declined, closed or display error");
            }
            Ok(Some(_)) => return Err(FAILED),
            Ok(None) => std::thread::sleep(Duration::from_millis(25)),
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(FAILED);
            }
        }
    }
}

// Retry publication of ACTIVE before selecting any target. After dismissal
// only the pinned objects can satisfy the check. Never acquire a new target.
fn wait_for<T>(
    until: Instant,
    stopped: &mut dyn FnMut() -> bool,
    mut check: impl FnMut() -> Result<T, &'static str>,
    transient: &[&str],
) -> Result<T, &'static str> {
    loop {
        if stopped() {
            return Err(CANCEL);
        }
        match check() {
            Err(why) if transient.contains(&why) && Instant::now() < until => {
                std::thread::sleep(Duration::from_millis(60));
            }
            result => return result,
        }
    }
}

pub(crate) fn ask(request: &ConfirmRequest, stopped: &mut dyn FnMut() -> bool) -> Result<FocusCheck, String> {
    let kind = action(&request.summary);
    let fail = move |stage: &str, reason: &str| format!("Freefall: {kind} blocked [{stage}]: {reason}");
    let budget = request.countdown_s.min(60.0).min(super::confirm_timeout_s() as f64);
    if budget <= 0.0 {
        return Err(fail("before dialog", TIMEOUT));
    }
    let deadline = Instant::now() + Duration::from_secs_f64(budget);
    let close_by = deadline - Duration::from_secs_f64((budget / 2.0).min(6.0));
    let mut bus = DbusSource::for_confirmation().map_err(|_| fail("before dialog", "AT-SPI bus unavailable"))?;
    let watching = bus.watch_focus();
    let before = wait_for(
        close_by.min(Instant::now() + Duration::from_secs(1)),
        stopped,
        || bus.focus(),
        &[NO_WINDOW],
    )
    .map_err(|why| {
        if !watching && why == NO_WINDOW {
            fail("before dialog", "no active window; focus subscription failed")
        } else {
            fail("before dialog", why)
        }
    })?;
    if Instant::now() >= close_by {
        return Err(fail("before dialog", TIMEOUT));
    }
    dialog(request, close_by, stopped).map_err(|why| fail("dialog", why))?;
    wait_for(
        deadline.min(Instant::now() + Duration::from_secs(5)),
        stopped,
        || bus.check_focus(&before),
        &[INACTIVE, UNFOCUSED],
    )
    .map_err(|why| fail("after allow", why))?;
    if stopped() {
        return Err(fail("after allow", CANCEL));
    }
    if Instant::now() >= deadline {
        return Err(fail("after allow", TIMEOUT));
    }
    Ok(Box::new(move || {
        if Instant::now() >= deadline {
            return Err(fail("before input", TIMEOUT));
        }
        bus.check_focus(&before).map_err(|why| fail("before input", why))?;
        if Instant::now() >= deadline {
            return Err(fail("before input", TIMEOUT));
        }
        Ok(())
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::{
        Client, ClientConfig, fakes,
        protocol::Mode,
        transport::{Transport, mem_pair},
    };
    use serde_json::json;

    #[test]
    fn untrusted_summary_never_reaches_dialog_text() {
        for verb in ["type", "press", "open", "click", "other"] {
            let text = description(&format!("{verb} <b>secret</b> $(secret)"));
            assert!(!text.contains("secret"));
            assert!(!text.contains('<'));
        }
    }

    #[test]
    fn task_consent_is_explicit_and_never_renders_unknown_text() {
        let prompt = task_prompt("click 1 2 (This task will submit a form. Allow Freefall to do it?)").unwrap();
        assert!(prompt.contains("формы") && prompt.contains("задачи"));
        assert!(task_prompt("click 1 2 (This task will secret. Allow Freefall to do it?)").is_none());
    }

    #[test]
    fn only_known_verbs_are_logged() {
        assert_eq!(action("TYPE: private"), "type");
        assert_eq!(action("click 12 23 (secret)"), "click");
        assert_eq!(action("hotkey ctrl+l"), "press");
        assert_eq!(action("private details"), "other");
    }

    #[test]
    fn only_transient_focus_states_are_retried() {
        let until = Instant::now() + Duration::from_secs(2);
        let mut states = [Err(NO_WINDOW), Ok(42)].into_iter();
        assert_eq!(
            wait_for(until, &mut || false, || states.next().unwrap(), &[NO_WINDOW]),
            Ok(42)
        );
        let mut states = [Err(INACTIVE), Err(UNFOCUSED), Ok(42)].into_iter();
        assert_eq!(
            wait_for(until, &mut || false, || states.next().unwrap(), &[INACTIVE, UNFOCUSED]),
            Ok(42)
        );
        let mut states = [Err("target role changed"), Ok(42)].into_iter();
        assert_eq!(
            wait_for(until, &mut || false, || states.next().unwrap(), &[INACTIVE, UNFOCUSED]),
            Err("target role changed")
        );
        assert_eq!(
            wait_for(Instant::now(), &mut || false, || Err::<(), _>(INACTIVE), &[INACTIVE]),
            Err(INACTIVE)
        );
        assert_eq!(wait_for(until, &mut || true, || Ok(()), &[INACTIVE]), Err(CANCEL));
    }

    #[test]
    #[ignore = "only on an isolated test display with an AT-SPI fixture and Zenity"]
    fn isolated_desktop_retry() {
        assert!(!std::io::IsTerminal::is_terminal(&std::io::stdin()));
        let (client, mut brain) = mem_pair();
        let (backends, handles) = fakes::backends(None);
        let mut cfg = ClientConfig::new("test");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, client, backends);
        c.guarded_confirm = Some(ask);
        let mut send = |kind: &str, data: serde_json::Value| {
            brain
                .send_text(json!({"type":kind,"session":"s_1","ts":1.0,"id":"b","data":data}).to_string())
                .unwrap();
        };
        send("session.created", json!({"session":"s_1","brain":"freefall/0.2"}));
        let t = Duration::from_secs(1);
        c.start(t).unwrap();
        c.capture_once().unwrap();
        let pointer = std::env::var_os("TEST_POINTER").is_some();
        let line = if pointer { "click 12 23" } else { r#"type "fixture""# };
        let command = |id: &str, confirmed| json!({"cmds":[{"cmd_id":id,"line":line,"frame_seq":1,"mode":"drive","confirmed":confirmed}]});
        if !pointer {
            send("computer.commands", command("c1", false));
            c.pump(t).unwrap();
            assert_eq!(c.results[0].error.as_deref(), Some("secure_field"));
        }
        assert!(handles.posted.borrow().is_empty());
        let request = match std::env::var("TEST_CONFIRM_REQUEST") {
            Ok(raw) => serde_json::from_str(&raw).unwrap(),
            Err(_) => {
                json!({"cmd_id":"c2","confirm_id":"k","summary":format!("{line} (requires approval)"),"countdown_s":60})
            }
        };
        send("confirm.request", request);
        c.pump(t).unwrap();
        eprintln!("{:?}", c.log);
        if let Ok(reason) = std::env::var("EXPECT_BLOCK") {
            assert!(c.log.iter().any(|s| s.contains(&reason)));
        }
        if std::env::var_os("TEST_SWITCH_FOCUS").is_some() {
            std::thread::sleep(Duration::from_millis(900));
        }
        send("computer.commands", command("c2", true));
        c.pump(t).unwrap();
        let expected = std::env::var("EXPECT_APPROVAL").as_deref() == Ok("yes");
        if std::env::var_os("TEST_SWITCH_FOCUS").is_some() {
            assert!(
                c.results
                    .last()
                    .unwrap()
                    .error
                    .as_deref()
                    .unwrap()
                    .contains("[before input]")
            );
        }
        assert_eq!(c.results.last().unwrap().ok, expected);
        assert_eq!(!handles.posted.borrow().is_empty(), expected);
    }
}
