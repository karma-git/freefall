//! No TTY: a local, single-action prompt. Never pass the wire summary to GTK,
//! the process list or a shell. The same accessibility bus must stay alive.
use crate::atspi_dbus::DbusSource;
use freefall_client_core::{protocol::ConfirmRequest, session::FocusCheck};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const LOST: &str = "Freefall: focus changed or could not be verified; action blocked";
const FAILED: &str = "Freefall: desktop confirmation unavailable; action blocked";
const CANCEL: &str = "Freefall: confirmation cancelled, stopped or timed out";

fn description(summary: &str) -> &'static str {
    match summary.split_whitespace().next() {
        Some("type") => "Ввести текст. Поле может быть паролем или его безопасность не установлена. Содержимое скрыто.",
        Some("press" | "hold") => "Нажать клавишу или элемент интерфейса. Это может отправить данные формы.",
        Some("click" | "double" | "drag") => "Выполнить действие мышью. Оно может изменить данные.",
        Some("open") => "Открыть приложение или ссылку. Адрес скрыт.",
        _ => "Выполнить действие, для которого требуется ваше согласие. Подробности скрыты.",
    }
}

fn dialog(summary: &str, deadline: Instant, stopped: &mut dyn FnMut() -> bool) -> Result<(), String> {
    if stopped() || Instant::now() >= deadline {
        return Err(CANCEL.into());
    }
    // Only desktop and locale settings. In particular, do not hand the GUI
    // helper the owner token, provider keys or the launcher's environment.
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
        .arg(format!(
            "--text={}\n\nРазрешить только это действие?",
            description(summary)
        ))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| FAILED)?;
    loop {
        if stopped() || Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err(CANCEL.into());
        }
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(_)) => return Err("Freefall: declined, closed or GUI unavailable".into()),
            Ok(None) => std::thread::sleep(Duration::from_millis(25)),
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(FAILED.into());
            }
        }
    }
}

pub(crate) fn ask(request: &ConfirmRequest, stopped: &mut dyn FnMut() -> bool) -> Result<FocusCheck, String> {
    // Brain waits 60s including setup, focus restoration and the reply.
    let budget = request.countdown_s.min(60.0).min(super::confirm_timeout_s() as f64);
    if budget <= 0.0 {
        return Err(CANCEL.into());
    }
    let deadline = Instant::now() + Duration::from_secs_f64(budget);
    let mut bus = DbusSource::for_confirmation().map_err(|_| FAILED)?;
    let before = bus.focus().map_err(|_| LOST)?;
    dialog(
        &request.summary,
        deadline - Duration::from_secs_f64((budget / 2.0).min(5.0)),
        stopped,
    )?;
    let until = deadline.min(Instant::now() + Duration::from_secs(2));
    loop {
        if stopped() || Instant::now() >= until {
            return Err(LOST.into());
        }
        if bus.check_focus(&before).is_ok() {
            break;
        }
        std::thread::sleep(Duration::from_millis(40));
    }
    if stopped() || Instant::now() >= deadline {
        return Err(CANCEL.into());
    }
    Ok(Box::new(move || {
        if Instant::now() >= deadline {
            return Err(CANCEL.into());
        }
        bus.check_focus(&before).map_err(|_| LOST)?;
        if Instant::now() >= deadline {
            return Err(CANCEL.into());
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
        let line = r#"type "fixture""#;
        let command = |id: &str, confirmed| json!({"cmds":[{"cmd_id":id,"line":line,"frame_seq":1,"mode":"drive","confirmed":confirmed}]});
        send("computer.commands", command("c1", false));
        c.pump(t).unwrap();
        assert_eq!(c.results[0].error.as_deref(), Some("secure_field"));
        assert!(handles.posted.borrow().is_empty());
        let request = match std::env::var("TEST_CONFIRM_REQUEST") {
            Ok(raw) => serde_json::from_str(&raw).unwrap(),
            Err(_) => {
                json!({"cmd_id":"c2","confirm_id":"k","summary":format!("{line} (always asks: credentials)"),"countdown_s":60})
            }
        };
        send("confirm.request", request);
        c.pump(t).unwrap();
        eprintln!("{:?}", c.log);
        if std::env::var_os("TEST_SWITCH_FOCUS").is_some() {
            std::thread::sleep(Duration::from_millis(900));
        }
        send("computer.commands", command("c2", true));
        c.pump(t).unwrap();
        let expected = std::env::var("EXPECT_APPROVAL").as_deref() == Ok("yes");
        if std::env::var_os("TEST_SWITCH_FOCUS").is_some() {
            assert_eq!(c.results[1].error.as_deref(), Some(LOST));
        }
        assert_eq!(c.results[1].ok, expected);
        assert_eq!(!handles.posted.borrow().is_empty(), expected);
    }
}
