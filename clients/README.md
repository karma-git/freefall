# Freefall clients for Windows and Linux

Rust workspace: `core` (shared, OS-neutral), `windows`, `linux`. The macOS
client is the Swift package in `app/` (moving to `clients/macos/`). Layout,
technology choice and first tasks: `MONOREPO.md`.

```
make test-clients       # every Rust test, plus end-to-end runs against the real brain with the fake model
make test-windows       # Windows crate only
make check-windows      # type-check the real Windows backends from any OS (needs the msvc target in rustup)
make test-linux         # Linux crate only
make check-linux        # type-check the Linux backends for x86_64 Linux from any OS (rustup target)
make e2e-linux          # Linux only: real backends against Xvfb, at-spi2-core and GTK windows
make appimage-linux     # Linux x86_64 only: AppImage with the bundled brain (the release workflow builds the published one)
make build-clients      # release binaries
```

The Windows client's real backends, its fixture app, end-to-end test and MSI
packaging: `windows/README.md`.

Every test runs on any OS: the OS seams (`core/src/backend.rs`: capture,
accessibility, input, process identity) have fakes (`core/src/fakes.rs`) that
never capture the real screen or touch the real pointer or keyboard. The
end-to-end tests start the brain with the scripted fake model
(`scripts/fake_brain.py`, loopback only, no key) when `FREEFALL_PYTHON` points
at a Python with the brain installed; `make test-clients` sets it.

Try a client against a local brain, with the fakes:

```
cargo run --manifest-path clients/Cargo.toml -p freefall-linux -- --fake --text "show me a dry run"
```

Modes: dry-run (the default), background (needs `--private`: it acts only on
the bound app), guide (explain, point and draw; the client refuses every
acting command itself) and Drive (requires explicit consent on Linux).

During a Background task the clients normally capture about once a second.
After a successful click, keystroke or accessibility action they check for
the result after about 250 ms. For actions in quick succession, they allow
about 500 ms for the last change to appear while continuing to listen for
commands and stops.

## Linux client

```
freefall-linux [--brain URL] [--text TEXT] [--mode dry-run|background|guide|drive] [--private NAME|pid:N]
               [--max-width N]
freefall-linux stop     stop the running client (see "Stop on any desktop")
```

### One private window on COSMIC / Wayland

Use the Python Brain **from this checkout** and the matching Linux client.
The Linux build needs Rust 1.89 or newer. Restart any running Vicinae Brain
on the updated code. From
the repository root, build and run against your local Brain, replacing
12345 with the PID of a single-window test app.

```sh
cargo build --locked --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire
clients/target/debug/freefall-linux --window-session --mode background \
  --private pid:12345 --brain ws://127.0.0.1:8765/v1/session --seconds 120 \
  --text 'Enter blue in the Search field and press Search' \
  --then 'Read the visible result without changing anything' </dev/null
```

Put `--window-session` first. In Orca, launch **one process** with each
follow-up as a separate `--then` argument. Each runs after the previous
task finishes, with a fresh observation, one WebSocket and the original
PipeWire stream. The time budget covers the whole sequence. No task is
automatically replayed. A stop, failed command or missing frame cancels
pending follow-ups.

Select the intended window in the system picker. The portal identifies a
window stream but does not reliably supply its PID. Decline if you selected
a different window. Freefall requires one AT-SPI top-level for that PID
and checks its bus object and process start time again before acting.
The Linux client uses /usr/bin/zenity even without a TTY. Review the
PID, request count, duration and recipients before granting access.
This one grant expires on exit. It ignores saved terminal approvals and
rejects `--yes`. A new process, target or Brain needs a fresh grant.

Routine actions use accessible controls. A click means a named control's
press action, focus requires the active window, typing needs EditableText
and scrolling needs a single visible scrollbar with a writable Value on
the requested axis. Chrome may expose too few controls even with accessibility
enabled. If so, stop and complete the step manually. No raw coordinate
clicks, global keystrokes, Drive or monitor fallback are available.
Risk checks remain active. Publishing, sending and other sensitive actions
can still ask separately or be blocked. Password rows are refused.

Run `clients/target/debug/freefall-linux stop` to revoke the session, or
use the shortcut printed at startup (Esc twice where supported). You can
also end sharing in the compositor. COSMIC controls the picker and any
shortcut permission dialog. A later process can request portal restore
only for the same boot, PID, start time and accessibility window identity.
The desktop may still ask again or supply no token. To forget a saved
choice, delete the token file printed on restore or revoke access in the
desktop. Cancelled or timed-out pickers are never retried automatically.

### Linux confirmation behavior

On Linux, `--yes` covers initial consent only. With a terminal, action
confirmations still use stdin. Without a terminal (including Vicinae Drive),
install Zenity at `/usr/bin/zenity` and enable AT-SPI support in the target
application. **Отклонить** is the default. **Разрешить** normally approves
one action. When the Brain asks about sending, submitting, publishing or
booking for the task, Zenity names that scope explicitly. Clients advertising
`linux.task-confirm.v1` also bind that approval to the initiating click and
recheck focus. Unknown task confirmation kinds are refused.
The prompt hides typed text. Closing it, stopping the agent, losing focus or
running out of time denies the action. The 60-second Brain deadline includes
setup and focus checks. `FREEFALL_CONFIRM_TIMEOUT_S` can shorten it.

Full-screen Linux Drive (Vicinae with Target blank) treats typing as
unknown by default. With owner verification and `linux.edit.v2`, request
an exact search or draft name using straight double quotes or «…».
Separate successive edits with a semicolon, in order. Examples for local forms:

- `Search for "Portal2"`
- `Найди «Minecraft с Куплиновым»`
- `Find "Hades II"; name the playlist draft "Evening Mix"`
- `Назови черновик плейлиста «Музыка для долгих поездок»`

The client parses the original CLI task locally. Every clause must be
understood. Each fragment is single-use, case-sensitive, at most 48 characters,
with simple words (Latin or Russian per word) and at most two edition digits.
Unrecognized instructions, code-like strings and sensitive terms fall back
to the normal checks. Avoid including private information. A public-looking
phrase can still be a secret and a web page can react to input immediately.
This feature grants no Return, send, publish or click approval.

The Brain requires a low risk score, checks sensitive context, field rules
and text policy, and requests a fresh `ax.query` binding. The client returns
only the ID, readiness, draft flag and an empty element list. It requires an
empty single-line HTML input with explicit name and no description. Examples
include `type=search` named Search, `type=text role=searchbox` named Search games,
or `type=text` named Draft playlist title. A generic Title or an ordinary text
box named Search is insufficient. See `linux/src/atspi_dbus.rs` for the
conservative label and attribute checks. The Brain still supports v1 clients.
An older Brain falls back to normal confirmation with a v2 client.

The client checks local AT-SPI metadata, character count, active window
and focused object before each character and after the edit. It never reads
field contents. Delivery and focus checks are not atomic. A layout mismatch,
focus change or page update may stop input after a prefix. A new edit requires
another empty verified field. Explicit confirmation requests always use the
normal dialog path.

For desktop prompts the client uses AT-SPI object references, roles and states to identify
the active window and focused object before asking, after dismissal and
before retrying. It never requests their text or names. An unavailable or
ambiguous target blocks the action. The client registers interest in focus
events for the duration of the request without changing desktop settings.
A focused control can be a button or another non-text object.

Each prompt has a numbered log entry such as
`confirm #1 action=type reason=unknown_focus approved=false`.
`secure_or_unknown` covers the secure-field guard, `unverified_text` the
task or text mismatch, and `unspecified` an older Brain or unknown code.
No prompt summary or entered text is copied to that entry.

The run log identifies the action and stage. `before dialog` means Zenity
has not been launched. For a missing active window or incomplete tree,
check that the app exposes accessibility. With a separate test profile,
Chrome on Linux may need both `ACCESSIBILITY_ENABLED=1` in its environment
and `--force-renderer-accessibility` at startup. `dialog` means no approval
was obtained. `after allow` means the original target could not be verified
after approval (up to five seconds for focus to return). `before input`
means the final check blocked the retry. Refocus the intended control and
start a new request. An approval never transfers to another object.

The Linux and Windows clients take `--text` and `--private` once per run; given
twice, the run stops with an error instead of dropping the first one. For
several tasks, put them in one `--text` as a numbered list, one task per line.

Screenshots are scaled down by a whole factor to at most 1920 px wide.
`--max-width N` (320 to 7680) sets another cap. A vision model on this
computer (Ollama, LM Studio, vLLM) can take over a minute to read a 1920 px
screenshot on a small GPU or the CPU; `--max-width 1280` sends 960 px on a
1920-wide screen and answers much sooner (public #1225). The brain gives a
model server on this computer up to 300 s per read, and a timeout with one
names this flag.

| Part | X11 | Wayland |
|---|---|---|
| Full screen (default) | root window, RandR monitors | ScreenCast portal, monitor source, PipeWire (`pipewire` feature) |
| Private mode (fail closed) | the target's own window pixmaps (Composite) on a black frame; windows by `_NET_WM_PID` plus /proc start time; a window shows only after Damage reports the app redrew all of it since its pixmap was made (first redirect, map, resize) | ScreenCast portal, window source (the compositor streams that one window) |
| Password manager windows (desktop apps) | the visible part blacked out of every frame, full screen and Private mode, by /proc name, executable or WM_CLASS, and the KDE wallet daemon's "KDE Wallet" and Seahorse's "Passwords and Keys" by exact WM_NAME (`privacy::is_password_manager`); a managed, non-32-bit window above covers it (`privacy::visible_vaults`); the list is read before and after each grab; `--show-password-managers` turns it off | not hidden: the portal hands over finished frames and lists no windows |
| Element tables (Private mode only) | AT-SPI over zbus, only connections whose pid (and start time) is the target, checked again for every bus name met while walking; password text never read (listed by role and frame only); full-screen prompts only check focus as described above | same |
| Background mode | AT-SPI Action (a press-like action only, never "action 0"), EditableText, Component.GrabFocus; pointer and keyboard untouched; coordinate input refused | same |
| Drive mode | XTest (refused while the user holds a modifier; the agent's own held keys do not count) | RemoteDesktop portal; in Private mode pointer points are relative to the picked window |
| Esc twice | XInput2 raw events; XTest input is tagged as the agent's | GlobalShortcuts portal stop shortcut (default Super+Esc), stops everything at once; counts only when the compositor reports the keys it bound |
| Stop on any desktop | `freefall-linux stop`, or `kill -USR1 <pid>` | same |

Every run prints at its start which stops are active, for example
`stop: press the stop shortcut (Super+Escape); or run freefall-linux stop ...;
or run kill -USR1 4242`, and, on its own line, why one that usually works is
missing (`stop: not available: the stop shortcut: ...`, with the portal's
own words). The sharing line after the yes names the same ones.

`freefall-linux stop` (`Freefall.AppImage stop`, or `freefall stop` with the
one-line install) creates `~/.freefall/stop` (always as a new file, mode
0600, so a link put there is refused, never followed; `~/.freefall` is made
or tightened to 0700). A running client checks for it
every 100 ms, removes it and stops everything at once, like Esc twice. It
needs nothing from the desktop, so it works where the stop shortcut can not
be bound (public #820, #2297, #2417, #2392): GNOME before 48 (no
GlobalShortcuts portal), GNOME without an installed `.desktop` file for the
app id ("An app id is required"), and Hyprland, which ignores the proposed
keys and binds none. To stop with one key there, add a custom shortcut in
the desktop's own keyboard settings that runs `freefall-linux stop` (GNOME:
Settings > Keyboard > Custom Shortcuts; Hyprland: `bind = SUPER SHIFT,
Escape, exec, freefall stop`; use the full path of the AppImage or of
`freefall-linux` when it is not on the desktop's PATH), or run it from
another terminal. SIGUSR1 to the
client's process id (printed at start) does the same. A stop file left from
before a run is removed when the run starts, so it never stops a new run.
Ctrl+C in the client's terminal also ends the run. Esc twice on X11 and the
stop shortcut on Wayland keep working as before, next to it, and if any of
these watchers ends, the run stops. The Linux client sends no voice, so a
spoken stop word does not apply to it.

Background mode needs at least one working stop (Esc twice, a bound stop
shortcut, or the stop file): without any, only dry-run and guide run, and
the refusal names each reason.
Portal calls time out (10 s for a call, 120 s for a dialog answer). The
screen-share picker gets one wait of 60 s for all its steps (each later
step still gets at least 10 s): before it may open, the client prints what
to pick (`waiting for your desktop's share picker: pick the screen to
share ...`, or, when it sends a saved choice, what to pick if the picker
opens anyway), and when nobody answers in time it
closes the request and stops with `nobody answered the desktop's share
picker within 60 s`, without opening the picker again. Drive mode on
Wayland needs the portal's RemoteDesktop interface; on a desktop whose
portal has none (xdg-desktop-portal-hyprland) the client says so before any
picker opens, and dry-run, guide and background (with `--private`) still
work there.
The screen-share dialog is remembered (public #2608): Freefall asks the
portal to keep the choice until revoked (`persist_mode` 2, on SelectSources
for a screencast, on SelectDevices for screencast plus remote desktop) and
sends back the `restore_token` the last Start returned, so after you allow
it once (KDE: "allow without asking next time") the next run starts without
the dialog. Tokens are kept in `~/.freefall/portal-restore/` (folder 0700,
files 0600), one per session kind and source: full screen has its own, and
a Private-mode window has one per `--private` name (the file is named by
the SHA-256 of the whole name), so a window picked for one app is never
restored for full screen or another app. Outside `--window-session`, `--private pid:N` is never
remembered: a later process with that number is another app. When a
remembered window is restored, the run prints one line naming the app and
the token file to delete to pick another window. A token is used once and
replaced by the new one. If the portal refuses a saved token, it is deleted
and the dialog shows again; a cancelled dialog is not asked again in that
run. To forget every choice, delete that folder (or revoke it in the
desktop's settings).
In drive mode both input backends track the keys and buttons the agent
holds and let go of them on Esc twice, a takeover, a failed post and exit (a
held button goes back to where it went down first); `computer.input.nack`
names what was released, and a hold counts as busy for takeover. With `--private NAME` on X11 the session starts on the monitor
that shows most of the app's top window, as on Windows.
After the Wayland portal opens the stream, Freefall waits up to 5 seconds
for the first usable PipeWire frame. If the portal omits the stream size
or reports an empty size, Freefall uses the frame dimensions.
The capture links only to the portal's own stream: by its `pipewire-serial`
(ScreenCast v6), or, from an older portal, by the node id that session
returned, and only when the portal's PipeWire remote lists that node. If it
does not, capture is refused; it never falls back to another node, such as
a camera.
Frames come as 32-bit RGB in shared memory or, for compositors that share
only DMA-BUFs and require a modifier (niri), as linear DMA-BUFs, which the
CPU reads directly. Tiled DMA-BUF layouts are not offered. If the compositor
and Freefall find no format in common, PipeWire's error ("no more input
formats") stops capture at once instead of after the 5 seconds.

`--private NAME` matches /proc comm, the executable name, X11 WM_CLASS or the
AT-SPI application name; two running instances are refused (use `pid:N`).
The client sends `platform: "linux"` in session.create (the core derives it
from the client name).

What has run where:

- macOS: every pure part (pixels and JPEG, window ownership, paint tracking,
  the AT-SPI walk over a scripted bus, key maps, XInput2 mapping, portal
  parsing, target resolution, the stop-monitor rule) is unit-tested;
  `make check-linux` type-checks and clippy-checks all Linux code except the
  `pipewire` module.
- Real Linux (Ubuntu 24.04, Xvfb, throwaway machine): `scripts/e2e.sh`
  passes, and `pw.rs` type-checks against libpipewire. The AppImage script
  has run there (see the PR).
- Real Wayland, reported by the contributors of the first-frame fix (#967)
  on their branches: Hyprland 0.56.2 with PipeWire 1.6.8 (Arch/Omarchy),
  full-screen and window capture against a loopback stub; GNOME (Ubuntu), a
  full-screen dry run against the brain with the fake model. KDE, wlroots
  and the RemoteDesktop portal still need live runs.
- Wayland Private mode: requires the portal to report a window `source_type`
  (ScreenCast v3+); streams with a monitor or omitted `source_type` are refused.
  No frame of the picked window is sent until it is drawn: frames that are all
  black (a buffer the compositor has not drawn into yet) are dropped, and the
  session fails if none is drawn in 5 s. The portal still does not say which
  process owns the picked window, so the binding is the user's pick in the
  dialog.

The AppImage script remaps build paths in the binary (`--remap-path-prefix`),
drops pip's `direct_url.json`, and fails if the home or repo path appears in
the client, the brain or its metadata.

Hosted services (public #1250): the brain the AppImage or the Windows client
starts by itself keeps the shell's keys but runs with `serve
--only-named-hosted`, so the safety check and speech-to-text use a hosted
model only when you named one (`decider` / `stt` in the config file,
`FREEFALL_DECIDER` / `FREEFALL_STT`, `--decider` / `--stt`). Both
clients print at the start of every run which hosted services the brain sends
the screen, text or audio to, from its `session.created`; a job an older brain
does not report is printed as "an unknown service". `Freefall.AppImage brain`
and `freefall-brain.cmd` run by hand do not add the flag.

On Linux, if `--brain URL` selects an endpoint other than the default
`ws://127.0.0.1:8765/v1/session`, the AppImage connects the client directly.
Start the brain at that endpoint separately. The client says that brain is
not verified, as for any brain this launch did not start.

Consent before the first frame: a run without `--text` connects, prints
"connected, no screen sent" and exits. It sends no frame, and the client
builds no screen or input backend for it (on Wayland no screen-share dialog).
A real run with `--text` names those hosted services, and the brain itself
when `--brain` is on another machine, then waits for Enter before its first
frame (`--yes` accepts without asking; no terminal and no `--yes` sends no
frame). What is shared and how to stop is printed after the yes. The yes is
kept per recipient in `~/.freefall/client-consent.json`
(`%USERPROFILE%\.freefall` on Windows), and a run that names a service not
accepted yet asks again, as the Mac app's disclosure does. `--fake` runs send
the fixture frame and do not ask.

Owner proof: a launcher that starts the brain (AppRun, `freefall.cmd`, the
Windows client's own start) gives it a fresh 32-byte token in
`FREEFALL_OWNER_TOKEN`, and the client the same token with
`FREEFALL_OWNER_BRAIN` naming that brain's URL. The client proves the token
with HMAC-SHA256 over a fresh nonce in `session.create` and stops with "brain
not verified" before any frame unless the brain proves it back in
`session.created` (the Mac app's handshake, `core/src/owner.rs`). A brain the
launch did not start is used but named: "brain not verified: this launch did
not start the brain". The Windows client starts its brain on the next free
port when another program (not a Freefall brain) holds the asked one.
`FREEFALL_OWNER_BRAIN` names the brain the token is for, so a token in the
environment is never offered to a brain at another address. Until the proof
matches, the client acts on nothing the brain sends. A brain started with a
token serves only the Freefall that started it, so a second launch while it
runs (a second AppImage, Start menu entry or terminal run) is refused: the
client says another Freefall is running and to close it first, and exits 3.

Dependencies are pinned exactly in `Cargo.toml` and fixed with checksums in
`Cargo.lock`; build with `--locked`. Add one only pinned, with a reason.
Linux: `x11rb` 0.13.2, `zbus` 6.9.0 (pure Rust), `jpeg-encoder` 0.6.1 (pure
Rust, all OSes), `pipewire` 0.9.2 (optional, needs libpipewire-0.3 and clang).
