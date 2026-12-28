# Security

Freefall can see your screen and, in `--live` mode, control your mouse and keyboard. Treat it like any tool with those powers.

## Reporting a vulnerability

Please report privately to the maintainers. Do not open a public issue for vulnerabilities. We aim to reply within 7 days.

On the public repository, open the **Security** tab and click **Report a vulnerability** to send a private report.

## Official downloads and look-alikes

The only official downloads are the release assets at https://github.com/walidboulanouar/freefall/releases and the install commands in the README. Other repos or sites that use the Freefall name are not maintained by us. Every release file is built in CI (`.github/workflows/release.yml`) and comes with `SHA256SUMS`, an SBOM and a signed build provenance attestation; the installers themselves are not code signed yet. Check a download against `SHA256SUMS` from the releases page before you install it (commands per platform: "Check a download" in the README), and report a look-alike repo or site in an issue.

## What the project guarantees

- **Disclosure first.** The app streams the whole screen to the model you pick by default and says so on one screen, accepted once, before any frame is sent; the menu bar shows what is sent and to whom while it runs. Private mode sends one app only. The command line injects nothing unless you pass `--live` and confirm at the prompt.
- **Kill switch.** Esc twice within 1 s stops the run and releases held keys. Real mouse or keyboard input pauses the agent. `--live` refuses to start if the listen-only input tap cannot be installed.
- **Confirmation for irreversible actions.** Sending a message or email, deleting, purchases and payments, and entering credentials ask first (the user can turn these off; quitting an app or closing a window or tab still asks). See the Safety section of the README.
- **Passwords stay out.** Password and secure text field values are never read or sent. On macOS the app also blacks out password fields in every frame before it is encoded. The focused password field is always covered, wherever it is: on the whole screen the focused application's focus is checked (so a prompt in another app's panel counts), in Private mode the shared app's. When the app cannot tell whether the focused element is a password field, cannot read its bounds, or does not have Accessibility access, it sends no frame. Other password fields of the front app (or the shared app) are hidden on a best-effort basis, from a scan refreshed at most every half second. Chrome and other Chromium browsers are asked to expose their page content to Accessibility. When a browser reports the page as the focused element, the app asks the page for its focused element and then for the element at the caret. No frame is sent when the page shows no content to Accessibility, when a read fails, or when neither answers and a check of that page has not yet found it free of password fields. While a session runs, these browsers build accessibility trees, which costs them some CPU and memory. This browser path has not yet been checked on a real Mac, so for now treat password fields in Chrome and other Chromium browsers as best effort. While frames are held for more than about 2 s, the app says why and the agent pauses instead of acting on an old screenshot; if the hold lasts, the run stops and names the cause. Fields an app does not report to Accessibility, custom controls, and the Python-only capture of `freefall run` are not covered.
- **No remote telemetry.** Timing logs are local JSONL files under `runs/`. Nothing is sent anywhere except the model and decision providers you configure.
- **No keys on disk.** Keys are read from environment variables at call time. Config files only name the variable. Logs record variable names, never values. Provider error messages are reduced to the error text.
- **A cloned repo cannot loosen the settings.** An `freefall.toml` in the working folder may set only a few harmless settings (more apps hidden from capture, the spoken language, the live model's end-of-speech pause, frames kept in memory, JPEG quality). Dry run, the turn, time and token limits, confirmations, the safety check, providers, keys and endpoints come only from your user config, `--config`, the environment or flags; the brain ignores the rest of that file and says so on stderr.
- **Pinned dependencies.** Exact versions in `pyproject.toml`.

## What you should know

- Screenshots of your screen are sent to the model provider you choose, and to the decision provider for risk and verification checks. Use a local server (`ollama:`, `lmstudio:`) if that is not acceptable.
- `runs/*.jsonl` contains the prompts and model output. Typed text (a password, a card number, any value Freefall types) is never written to it, nor to `tasks.sqlite`, `brain.log` or the app's `history.json`: only its length and a kind, such as `[typed 12 chars: password]`. Your requests are kept as you wrote them (a task runs again from its title), so a password you put in a request stays in it. Keep the logs private all the same.
- Password manager desktop apps: the Mac app and the Windows and Linux (X11) clients black out the visible part of their windows in every frame they send, by default: 1Password, Bitwarden, KeePassXC, KeePass, Dashlane, LastPass, Proton Pass and the system's password windows (Keychain Access and Passwords on macOS, Credential Manager on Windows, Passwords and Keys and KDE Wallet on Linux). To turn it off, clear Settings > Privacy > Hide password managers in the Mac app, or pass `--show-password-managers` to the Windows and Linux clients. Browser extension popups and web vaults are not covered, and neither is Linux Wayland. The command line (`freefall run`) on macOS leaves the same apps out of its ScreenCaptureKit capture; its `mss` fallback does not, and `--exclude-app <bundle id>` adds more apps.
- Command line: grant Screen Recording, Accessibility and Input Monitoring only to the terminal you run it from. Mac app: grant Screen Recording, Accessibility and Microphone to Freefall itself (Input Monitoring only if macOS asks), not to a terminal.
