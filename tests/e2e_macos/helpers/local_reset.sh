#!/bin/bash
# The base state for `--backend local` (scripts/e2e/local.py), where the test
# VM is this machine itself and no clone per case exists:
#
#   local_reset.sh save      once, after seeding: copy what the cases change
#   local_reset.sh restore   before each case: put it all back
#
# What the cases change: files in the test folders, the Trash, Freefall's own
# memory, Mail, Notes, Calendar, Safari and TextEdit data, saved window
# state, five `defaults` domains and the clipboard. Restore quits the apps first (and the agents that
# hold their databases open), so no app writes while its data is copied back.
#
# It rewrites the logged-in user's data, so like agent_service.sh it runs only
# inside the test VM: on any machine without /etc/freefall-e2e-vm it stops
# before doing anything (exit 3).
set -u
marker=/etc/freefall-e2e-vm  # fixed on purpose: no variable can point it elsewhere
if ! { [ -f "$marker" ] && [ "$(cat "$marker" 2>/dev/null)" = "freefall-e2e-vm" ]; }; then
  echo "local_reset.sh: refusing to run: $marker is missing, so this is not the Freefall e2e test VM" >&2
  exit 3
fi

base="$HOME/E2E/base"
dirs=(
  Desktop Documents Downloads Projects scratch .Trash
  # Freefall's own data (memory, recent tasks): a case must not see the last one's.
  .freefall
  "E2E/mail"
  "Library/Mail"
  "Library/Containers/com.apple.mail"
  "Library/Group Containers/group.com.apple.notes"
  "Library/Containers/com.apple.Notes"
  "Library/Calendars"
  "Library/Group Containers/group.com.apple.calendar"
  "Library/Safari"
  "Library/Containers/com.apple.Safari"
  "Library/Containers/com.apple.TextEdit"
  "Library/Saved Application State"
)
domains=(com.apple.menuextra.clock com.apple.dock NSGlobalDomain com.apple.finder com.apple.screencapture)
apps=(Mail Notes Calendar Safari TextEdit "Visual Studio Code" "System Settings" Preview Terminal Freefall
  Calculator Numbers "Google Chrome" Maps Blender)
# Processes that keep the apps' data open after the apps quit.
agents=(CalendarAgent SafariBookmarksSyncAgent com.apple.Safari.History NotesMigratorService)
# calaccessd is macOS 26's calendar daemon (CalendarAgent before it): a restore
# under it makes it abort on a SQLite I/O error, and Calendar then hangs waiting
# for it. It is not killed: launchd throttles its respawn exponentially, so after
# a few resets with a kill -9 each, Calendar opened with no window and waited
# minutes for it (macOS 26.6.2: calendar-003 to 010 failed in setup, launchd
# showing "spawn scheduled" after 22 runs). It is booted out of launchd
# before the copy (it cannot respawn mid-restore) and bootstrapped after, which
# also resets the throttle.
calaccessd_plist=/System/Library/LaunchAgents/com.apple.calaccessd.plist
calaccessd_job="gui/$(id -u)/com.apple.calaccessd"

calaccessd_stop() {
  [ -f "$calaccessd_plist" ] || return 0
  /usr/bin/perl -e 'alarm 15; exec @ARGV' launchctl bootout "$calaccessd_job" >/dev/null 2>&1
  pkill -9 -x calaccessd 2>/dev/null
  true
}

calaccessd_start() {
  [ -f "$calaccessd_plist" ] || return 0
  launchctl print "$calaccessd_job" >/dev/null 2>&1 ||
    /usr/bin/perl -e 'alarm 15; exec @ARGV' launchctl bootstrap "gui/$(id -u)" "$calaccessd_plist" >/dev/null 2>&1
  true
}

# The keys a defaults domain has now and its base plist does not, one per line.
EXTRA_KEYS_PY='
import plistlib, subprocess, sys
now = plistlib.loads(subprocess.run(["defaults", "export", sys.argv[1], "-"], capture_output=True).stdout or b"<plist><dict/></plist>")
base = plistlib.load(open(sys.argv[2], "rb"))
print("\n".join(k for k in now if k not in base and " " not in k))
'

# VS Code reopens its last session's windows and unsaved files, so a case's
# start state could already hold the file the case asks for (editor-002 passed
# at its start): set window.restoreWindows to none in its user settings (kept
# if unreadable), and its backups go (below).
CODE_NO_RESTORE_PY='
import json, os, sys
path = sys.argv[1]
try:
    cur = json.load(open(path)) if os.path.exists(path) else {}
except ValueError:
    sys.exit(0)
if cur.get("window.restoreWindows") != "none":
    cur["window.restoreWindows"] = "none"
    json.dump(cur, open(path, "w"), indent=2)
'

quit_all() {
  for app in "${apps[@]}"; do
    /usr/bin/perl -e 'alarm 8; exec @ARGV' /usr/bin/osascript -e "if application \"$app\" is running then tell application \"$app\" to quit saving no" >/dev/null 2>&1
  done
  sleep 1
  for app in "${apps[@]}" Code; do pkill -9 -x "$app" 2>/dev/null; done
  for name in background_writer.sh slow_dialog.sh busy_note.sh; do pkill -f "E2E/helpers/$name" 2>/dev/null; done
  for a in "${agents[@]}"; do pkill -9 -x "$a" 2>/dev/null; done
  calaccessd_stop
  /usr/bin/osascript -e 'tell application "Finder" to close every window' >/dev/null 2>&1
  true
}

# Calculator (macOS 26) keeps its last input and result in its preferences
# (RestoreInputValue, LastResultValue) and its history in its store, and shows
# them at the next launch: real-002, 003 and 072 started on the last run's
# "...+2,262+4" and never showed the number alone. Every case starts at 0
# with no history, as on a fresh install. The base never saved this container,
# so it is cleared here rather than copied back.
calculator_fresh() {
  defaults delete com.apple.calculator RestoreInputValue >/dev/null 2>&1
  defaults delete com.apple.calculator LastResultValue >/dev/null 2>&1
  rm -f "$HOME/Library/Containers/com.apple.calculator/Data/Library/Application Support/default.store"*
  true
}

# The test Mail account's IMAP server (dovecot on 127.0.0.1:143, run from
# ~/E2E/dovecot) keeps its mail in a Maildir: mail_home and mail_path in
# ~/E2E/dovecot/dovecot.conf, ~/E2E/maildir/Maildir on the test Macs. That is
# outside the dirs copied back above, so a draft one run saved there stayed,
# and Mail could sync it back during a later run's 40 s draft check: a run
# that did nothing passed (mail-002, 003, 014, multi-006). Every case starts
# with the server's Drafts empty (Mail has quit, so it cannot save one
# meanwhile; dovecot sees the files gone at its next look at the Maildir).
server_drafts_clear() {
  local conf="$HOME/E2E/dovecot/dovecot.conf" home path md sub left
  home=$(sed -n 's/^[[:space:]]*mail_home[[:space:]]*=[[:space:]]*//p' "$conf" 2>/dev/null | head -n 1)
  path=$(sed -n 's/^[[:space:]]*mail_path[[:space:]]*=[[:space:]]*//p' "$conf" 2>/dev/null | head -n 1)
  home=${home:-$HOME/E2E/maildir}
  path=${path:-~/Maildir}
  case $path in "~/"*) md="$home/${path#\~/}" ;; *) md=$path ;; esac
  [ -d "$md/.Drafts" ] || return 0
  for sub in cur new tmp; do
    [ -d "$md/.Drafts/$sub" ] && find "$md/.Drafts/$sub" -type f -delete
  done
  left=$(find "$md/.Drafts/cur" "$md/.Drafts/new" "$md/.Drafts/tmp" -type f 2>/dev/null | wc -l | tr -d ' ')
  if [ "$left" != 0 ]; then
    echo "local_reset.sh: $left drafts still on the test mail server in $md/.Drafts" >&2
    return 1
  fi
  return 0
}

case "${1:-}" in
  save)
    quit_all
    mkdir -p "$base/files" "$base/defaults"
    : > "$base/absent"
    for d in "${dirs[@]}"; do
      if [ -e "$HOME/$d" ]; then
        mkdir -p "$base/files/$d"
        rsync -a --delete "$HOME/$d/" "$base/files/$d/" || { echo "local_reset.sh: could not save ~/$d" >&2; exit 1; }
      else
        printf '%s\n' "$d" >> "$base/absent"
      fi
    done
    for dom in "${domains[@]}"; do
      defaults export "$dom" "$base/defaults/$dom.plist" || exit 1
    done
    calaccessd_start
    date -u +%FT%TZ > "$base/saved_at"
    echo "saved the base state to $base"
    ;;
  restore)
    [ -f "$base/saved_at" ] || { echo "local_reset.sh: no base state: run local_reset.sh save once after seeding" >&2; exit 1; }
    quit_all
    server_drafts_clear || exit 1
    # The last case's project files as it left them (the editor cases'
    # end state), kept with its run logs below.
    if [ -d "$HOME/Projects" ] && [ -n "$(ls -A "$HOME/E2E/runs" "$HOME/E2E/app-runs" 2>/dev/null)" ]; then
      mkdir -p "$HOME/E2E/runs/.end-state" && rsync -a "$HOME/Projects/" "$HOME/E2E/runs/.end-state/Projects/"
    fi
    for d in "${dirs[@]}"; do
      if [ -d "$base/files/$d" ]; then
        mkdir -p "$HOME/$d"
        rsync -a --delete "$base/files/$d/" "$HOME/$d/" || { echo "local_reset.sh: could not restore ~/$d" >&2; exit 1; }
      elif grep -qxF -- "$d" "$base/absent"; then
        rm -rf "${HOME:?}/$d"
      fi
    done
    for dom in "${domains[@]}"; do
      [ -f "$base/defaults/$dom.plist" ] || continue
      # import adds and overwrites keys but keeps one the base does not have
      # (Dark mode left set by settings-002 passed the next run's start check):
      # delete those first.
      for key in $(/usr/bin/python3 -c "$EXTRA_KEYS_PY" "$dom" "$base/defaults/$dom.plist"); do
        defaults delete "$dom" "$key" 2>/dev/null
      done
      defaults import "$dom" "$base/defaults/$dom.plist"
    done
    code_user="$HOME/Library/Application Support/Code/User"
    [ -d "$code_user" ] && /usr/bin/python3 -c "$CODE_NO_RESTORE_PY" "$code_user/settings.json"
    # Unsaved files an earlier case left: VS Code restores them into its empty
    # window whatever restoreWindows says (main.py was open at editor-002's start).
    rm -rf "${HOME:?}/Library/Application Support/Code/Backups"
    calculator_fresh
    calaccessd_start
    # The last case's run logs stay readable after the run, in E2E/archive.
    if [ -n "$(ls -A "$HOME/E2E/runs" "$HOME/E2E/app-runs" 2>/dev/null)" ]; then
      kept="$HOME/E2E/archive/$(date -u +%Y%m%dT%H%M%S)-$$"
      mkdir -p "$kept"
      for d in runs app-runs spool; do [ -d "$HOME/E2E/$d" ] && mv "$HOME/E2E/$d" "$kept/$d"; done
    fi
    rm -rf "${HOME:?}/E2E/runs" "${HOME:?}/E2E/app-runs" "${HOME:?}/E2E/spool"
    mkdir -p "$HOME/E2E/runs" "$HOME/E2E/app-runs" "$HOME/E2E/spool"
    printf '' | pbcopy
    # The app is running and idle at the start of every case, as after a login:
    # ready once its session with the brain is open (the brain's session log
    # appears in E2E/app-runs), or after 30 s.
    if [ -d "$HOME/Applications/Freefall.app" ]; then
      open -g "$HOME/Applications/Freefall.app"
      for _ in $(seq 1 60); do
        ls "$HOME/E2E/app-runs/"*.jsonl >/dev/null 2>&1 && break
        sleep 0.5
      done
    fi
    sleep 2
    true
    ;;
  *)
    echo "usage: local_reset.sh save|restore" >&2
    exit 2
    ;;
esac
