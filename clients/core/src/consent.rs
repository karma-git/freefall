//! Consent before the first frame of a real run, as the Mac app's disclosure
//! screen (`Disclosure.Consent`): the user sees who receives the screen, text
//! and audio, and says yes before anything is captured. The answer is kept
//! per set of recipients in `~/.freefall/client-consent.json`: a run whose
//! recipients were all accepted before goes ahead, a new one (another model,
//! a hosted safety check) asks again. Everything staying on this computer
//! still needs the first yes.
//!
//! `--fake` runs send the fixture frame, never this computer's screen, and do
//! not ask.

use std::collections::BTreeSet;
use std::io::{BufRead, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::sync::mpsc::{RecvTimeoutError, channel};
use std::time::Duration;

use serde::{Deserialize, Serialize};

/// The file the accepted recipients live in, under `~/.freefall`.
pub const FILE: &str = "client-consent.json";

/// Shows the question and reads the answer; None when no one can answer.
/// While the answer is pending it calls `idle` again and again: the runner
/// reads the brain socket there, so the brain's keepalive pings are answered
/// and a user who takes a minute to read the question does not lose the
/// session (public #2555).
pub type Ask = Box<dyn FnMut(&str, &mut dyn FnMut()) -> Option<String>>;

/// How long the terminal question waits for a line before calling `idle`.
const IDLE_EVERY: Duration = Duration::from_millis(50);

/// Names the recipients and asks for a yes, once per recipient set.
pub struct Gate {
    /// Where the accepted set is kept. None: nothing is remembered (no home).
    path: Option<PathBuf>,
    /// `--yes`: the user accepted on the command line.
    yes: bool,
    /// Shows the question and reads the answer. None: no one can answer
    /// (no terminal, end of input).
    ask: Ask,
    /// What is shared and how to stop, printed once the user said yes.
    sharing: Option<String>,
    graphical: bool,
}

#[derive(Serialize, Deserialize, Default)]
struct Stored {
    accepted: BTreeSet<String>,
}

impl Gate {
    pub fn new(path: Option<PathBuf>, yes: bool, ask: Ask) -> Self {
        Gate {
            path,
            yes,
            ask,
            sharing: None,
            graphical: false,
        }
    }

    /// One graphical grant for this connection. The callback receives the
    /// recipients only. Neither --yes nor the terminal consent file applies.
    pub fn session(ask: Ask) -> Self {
        Self {
            graphical: true,
            ..Self::new(None, false, ask)
        }
    }

    /// Print `line` (what is shared, how to stop) after the yes, not before
    /// the question.
    pub fn sharing(mut self, line: String) -> Self {
        self.sharing = Some(line);
        self
    }

    /// The gate of a real run in a terminal: `~/.freefall/client-consent.json`,
    /// the question on stderr and the answer from stdin.
    pub fn terminal(yes: bool) -> Self {
        Gate::new(default_path(), yes, Box::new(ask_terminal))
    }

    /// The recipients accepted so far; None before the first yes.
    fn accepted(&self) -> Option<BTreeSet<String>> {
        let text = std::fs::read_to_string(self.path.as_ref()?).ok()?;
        serde_json::from_str::<Stored>(&text).ok().map(|s| s.accepted)
    }

    fn remember(&self, accepted: BTreeSet<String>) -> Result<(), String> {
        let Some(path) = &self.path else { return Ok(()) };
        if let Some(dir) = path.parent() {
            create_private_dir(dir).map_err(|e| format!("cannot keep the consent in {}: {e}", dir.display()))?;
        }
        let text = serde_json::to_string_pretty(&Stored { accepted }).expect("a set of strings serializes");
        std::fs::write(path, text).map_err(|e| format!("cannot keep the consent in {}: {e}", path.display()))
    }

    /// Ok once the user accepted every name in `recipients` (now or on an
    /// earlier run); an error, and no frame, otherwise. `output` gets the
    /// line that says which way it went. `idle` runs while the question waits
    /// for an answer (see [`Ask`]).
    pub fn check(
        &mut self,
        recipients: &[String],
        output: &mut dyn FnMut(String),
        idle: &mut dyn FnMut(),
    ) -> Result<(), String> {
        let before = self.accepted();
        let new: Vec<&String> = recipients
            .iter()
            .filter(|r| !before.as_ref().is_some_and(|a| a.contains(*r)))
            .collect();
        if before.is_some() && new.is_empty() {
            output("consent: accepted on an earlier run for these recipients".into());
            output_sharing(&self.sharing, output);
            return Ok(());
        }
        let whom = if recipients.is_empty() {
            "the brain on this computer; it names no hosted service".to_string()
        } else {
            recipients.join(", ")
        };
        if self.yes {
            output(format!("consent: accepted with --yes for {whom}"));
        } else {
            let changed = if before.is_some() {
                let names: Vec<&str> = new.iter().map(|s| s.as_str()).collect();
                format!(
                    " The recipients changed since you last accepted: {} is new.",
                    names.join(", ")
                )
            } else {
                String::new()
            };
            let question = format!(
                "Freefall sends your screen, the text you type and the text of the app you use to {whom}, \
                 while this run lasts.{changed} No screen is sent before you accept. \
                 Press Enter to accept, or type n and Enter to stop: "
            );
            let answer = (self.ask)(if self.graphical { &whom } else { &question }, idle);
            let yes = answer.as_deref().is_some_and(|a| {
                let a = a.trim().to_ascii_lowercase();
                (!self.graphical && a.is_empty()) || a == "y" || a == "yes"
            });
            if !yes {
                return Err(match answer {
                    None => "no screen sent: Freefall needs your yes before the first frame, and no one could \
                             answer (no terminal). Run it in a terminal, or add --yes to accept the recipients \
                             it names."
                        .into(),
                    Some(_) => "no screen sent: you did not accept".into(),
                });
            }
            output(format!("consent: accepted for {whom}"));
        }
        let mut accepted = before.unwrap_or_default();
        accepted.extend(recipients.iter().cloned());
        self.remember(accepted)?;
        output_sharing(&self.sharing, output);
        Ok(())
    }
}

fn output_sharing(sharing: &Option<String>, output: &mut dyn FnMut(String)) {
    if let Some(line) = sharing {
        output(line.clone());
    }
}

/// `~/.freefall/client-consent.json`: the user's home, USERPROFILE first on
/// Windows (a HOME set by Git Bash or MSYS may point elsewhere), HOME first
/// everywhere else.
pub fn default_path() -> Option<PathBuf> {
    let order = if cfg!(windows) {
        ["USERPROFILE", "HOME"]
    } else {
        ["HOME", "USERPROFILE"]
    };
    let home = order
        .iter()
        .find_map(|name| std::env::var_os(name).filter(|h| !h.is_empty()))?;
    Some(Path::new(&home).join(".freefall").join(FILE))
}

fn create_private_dir(dir: &Path) -> std::io::Result<()> {
    if dir.is_dir() {
        return Ok(());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir)
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)
    }
}

/// The question on stderr, the answer from stdin; None when stdin is not a
/// terminal (a menu entry, a pipe) or at end of input. The line is read on a
/// thread of its own so `idle` keeps running while the user reads.
fn ask_terminal(question: &str, idle: &mut dyn FnMut()) -> Option<String> {
    if !std::io::stdin().is_terminal() {
        return None;
    }
    eprint!("{question}");
    let _ = std::io::stderr().flush();
    let (tx, rx) = channel();
    std::thread::Builder::new()
        .name("consent-answer".into())
        .spawn(move || {
            let mut line = String::new();
            let answer = match std::io::stdin().lock().read_line(&mut line) {
                Ok(0) | Err(_) => None,
                Ok(_) => Some(line),
            };
            let _ = tx.send(answer);
        })
        .ok()?;
    wait_for_answer(&rx, idle)
}

/// The answer from `rx`, calling `idle` every [`IDLE_EVERY`] until it comes.
fn wait_for_answer(rx: &std::sync::mpsc::Receiver<Option<String>>, idle: &mut dyn FnMut()) -> Option<String> {
    loop {
        match rx.recv_timeout(IDLE_EVERY) {
            Ok(answer) => return answer,
            Err(RecvTimeoutError::Timeout) => idle(),
            Err(RecvTimeoutError::Disconnected) => return None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use std::rc::Rc;

    fn dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("freefall-consent-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        d
    }

    fn names(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    /// A gate that answers `answers` in order and records each question.
    fn gate(path: &Path, yes: bool, answers: &[Option<&str>]) -> (Gate, Rc<RefCell<Vec<String>>>) {
        let asked = Rc::new(RefCell::new(Vec::new()));
        let log = asked.clone();
        let mut answers: Vec<Option<String>> = answers.iter().map(|a| a.map(String::from)).collect();
        answers.reverse();
        let ask = Box::new(move |q: &str, _idle: &mut dyn FnMut()| {
            log.borrow_mut().push(q.to_string());
            answers.pop().flatten()
        });
        (Gate::new(Some(path.to_path_buf()), yes, ask), asked)
    }

    #[test]
    fn enter_accepts_once_per_recipient_set_and_a_new_company_asks_again() {
        let d = dir("sets");
        let path = d.join(".freefall").join(FILE);
        let mut out = Vec::new();
        let (mut g, asked) = gate(&path, false, &[Some("\n"), Some("")]);
        g.check(&names(&["Anthropic"]), &mut |l| out.push(l), &mut || {})
            .unwrap();
        assert_eq!(asked.borrow().len(), 1);
        assert!(asked.borrow()[0].contains("to Anthropic"), "{:?}", asked.borrow());
        // The same set on a later run: no question.
        g.check(&names(&["Anthropic"]), &mut |l| out.push(l), &mut || {})
            .unwrap();
        assert_eq!(asked.borrow().len(), 1);
        // A hosted safety check adds OpenAI: ask again, naming what is new.
        g.check(&names(&["Anthropic", "OpenAI"]), &mut |l| out.push(l), &mut || {})
            .unwrap();
        assert_eq!(asked.borrow().len(), 2);
        assert!(asked.borrow()[1].contains("OpenAI is new"), "{:?}", asked.borrow());
        // A subset of what was accepted is covered.
        g.check(&names(&["OpenAI"]), &mut |l| out.push(l), &mut || {}).unwrap();
        assert_eq!(asked.borrow().len(), 2);
        assert!(out[0].starts_with("consent: accepted for Anthropic"), "{out:?}");
        assert!(out[1].contains("earlier run"), "{out:?}");
        let stored = std::fs::read_to_string(&path).unwrap();
        assert!(stored.contains("Anthropic") && stored.contains("OpenAI"), "{stored}");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(path.parent().unwrap()).unwrap().permissions().mode();
            assert_eq!(mode & 0o077, 0, "~/.freefall stays private");
        }
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn no_answer_or_a_no_sends_nothing_and_remembers_nothing() {
        let d = dir("refuse");
        let path = d.join(FILE);
        let (mut g, _) = gate(&path, false, &[None, Some("n\n")]);
        let err = g.check(&names(&["OpenAI"]), &mut |_| {}, &mut || {}).unwrap_err();
        assert!(err.starts_with("no screen sent") && err.contains("--yes"), "{err}");
        let err = g.check(&names(&["OpenAI"]), &mut |_| {}, &mut || {}).unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert!(!path.exists());
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn everything_local_still_needs_the_first_yes() {
        let d = dir("local");
        let path = d.join(FILE);
        let (mut g, asked) = gate(&path, false, &[None]);
        assert!(g.check(&[], &mut |_| {}, &mut || {}).is_err());
        assert!(asked.borrow()[0].contains("names no hosted service"));
        let (mut g, _) = gate(&path, false, &[Some("y\n")]);
        g.check(&[], &mut |_| {}, &mut || {}).unwrap();
        let (mut g, asked) = gate(&path, false, &[]);
        g.check(&[], &mut |_| {}, &mut || {}).unwrap();
        assert!(asked.borrow().is_empty(), "accepted once");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn yes_on_the_command_line_accepts_without_asking_and_is_kept() {
        let d = dir("yes");
        let path = d.join(FILE);
        let (mut g, asked) = gate(&path, true, &[]);
        let mut out = Vec::new();
        g.check(&names(&["Google"]), &mut |l| out.push(l), &mut || {}).unwrap();
        assert!(asked.borrow().is_empty());
        assert_eq!(out, ["consent: accepted with --yes for Google"]);
        let (mut g, asked) = gate(&path, false, &[]);
        g.check(&names(&["Google"]), &mut |_| {}, &mut || {}).unwrap();
        assert!(asked.borrow().is_empty());
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_corrupt_consent_file_asks_again_and_is_replaced() {
        let d = dir("corrupt");
        let path = d.join(FILE);
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(&path, b"{not json").unwrap();
        let (mut g, asked) = gate(&path, false, &[None]);
        assert!(g.check(&names(&["OpenAI"]), &mut |_| {}, &mut || {}).is_err());
        assert_eq!(asked.borrow().len(), 1, "an unreadable file is no yes");
        let (mut g, _) = gate(&path, false, &[Some("")]);
        g.check(&names(&["OpenAI"]), &mut |_| {}, &mut || {}).unwrap();
        let (mut g, asked) = gate(&path, false, &[]);
        g.check(&names(&["OpenAI"]), &mut |_| {}, &mut || {}).unwrap();
        assert!(asked.borrow().is_empty(), "the new yes replaced it");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn the_sharing_line_comes_after_the_yes_only() {
        let d = dir("sharing");
        let path = d.join(FILE);
        let mut out = Vec::new();
        let (g, asked) = gate(&path, false, &[None, Some("")]);
        let mut g = g.sharing("Freefall is sharing your full screen".into());
        assert!(g.check(&names(&["OpenAI"]), &mut |l| out.push(l), &mut || {}).is_err());
        assert!(out.is_empty(), "{out:?}");
        assert!(asked.borrow()[0].contains("No screen is sent before you accept"));
        g.check(&names(&["OpenAI"]), &mut |l| out.push(l), &mut || {}).unwrap();
        assert_eq!(
            out,
            ["consent: accepted for OpenAI", "Freefall is sharing your full screen"]
        );
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn a_slow_answer_keeps_calling_idle_until_it_comes() {
        // public #2555: the terminal question used to block in read_line, so
        // nothing read the brain socket and its keepalive closed the session.
        // The answer comes only once idle has run 4 times while it is pending
        // (counted, not 4 calls in a 400 ms window, which a busy runner can
        // shrink to 3). Should idle stop running, the 10 s guard answers and
        // the count below fails.
        let (tx, rx) = channel();
        let (idled, idle_calls) = channel::<()>();
        let answer = std::thread::spawn(move || {
            for _ in 0..4 {
                if idle_calls.recv_timeout(Duration::from_secs(10)).is_err() {
                    break;
                }
            }
            tx.send(Some("\n".to_string())).unwrap();
        });
        let mut idles = 0;
        let mut idle = || {
            idles += 1;
            let _ = idled.send(());
        };
        assert_eq!(wait_for_answer(&rx, &mut idle).as_deref(), Some("\n"));
        answer.join().unwrap();
        assert!(idles >= 4, "idle ran {idles} times before the answer");
        // The reader thread gone without an answer: no one answered.
        let (tx, rx) = channel::<Option<String>>();
        drop(tx);
        assert_eq!(wait_for_answer(&rx, &mut || {}), None);
    }
}
