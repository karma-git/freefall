#!/bin/bash
# The agent service in the VM's GUI session (a LaunchAgent of the test user,
# README "The agent in the VM"). Takes requests from ~/E2E/spool:
#
#   live, dry-run  Freefall's CLI on the VM's own screen, one at a time. A
#                  confirmation is never answered (stdin is closed), so the
#                  gate's answer is no.
#   app            typed into the Freefall app's input the way a user does
#                  (its open shortcut, shift+cmd+space, then the text and
#                  Return), at once, even while an earlier task still runs:
#                  the app decides whether to queue it or refuse it as busy.
#
# It types and clicks as the logged-in user, so it runs only inside the test
# VM: the image setup writes /etc/freefall-e2e-vm (README, step 6), and on
# any machine without that file it stops before doing anything (exit 3).
set -u
marker=/etc/freefall-e2e-vm  # fixed on purpose: no variable can point it elsewhere

in_vm() {
  [ -f "$marker" ] && [ "$(cat "$marker" 2>/dev/null)" = "freefall-e2e-vm" ]
}

if ! in_vm; then
  echo "agent_service.sh: refusing to run: $marker is missing, so this is not the Freefall e2e test VM" >&2
  exit 3
fi

spool="$HOME/E2E/spool"
py="$HOME/freefall/.venv/bin/python"
mkdir -p "$spool"

type_into_app() {
  in_vm || { echo "not the e2e VM: nothing typed" >&2; return 3; }
  # keystroke types only what the keyboard layout has keys for ("Réglages"
  # arrives as "Raglages"): text with a non-ASCII character goes in as
  # Unicode key events (type_text.py); ASCII keeps keystroke.
  if LC_ALL=C printf '%s' "$1" | LC_ALL=C grep -q '[^ -~]'; then
    /usr/bin/osascript -e 'tell application "System Events" to key code 49 using {shift down, command down}' &&
      sleep 0.5 &&
      "$py" "$(dirname "$0")/type_text.py" "$1" &&
      /usr/bin/osascript -e 'tell application "System Events" to key code 36'
    return
  fi
  /usr/bin/osascript \
    -e 'on run argv' \
    -e 'tell application "System Events"' \
    -e 'key code 49 using {shift down, command down}' \
    -e 'delay 0.5' \
    -e 'keystroke (item 1 of argv)' \
    -e 'key code 36' \
    -e 'end tell' \
    -e 'end run' "$1"
}

while true; do
  for req in "$spool"/*.req; do
    [ -e "$req" ] || continue
    id="$(basename "$req" .req)"
    runs="$(sed -n 1p "$req")"; timeout="$(sed -n 2p "$req")"
    provider="$(sed -n 3p "$req")"; mode="$(sed -n 4p "$req")"
    text="$(sed -n '5,$p' "$req")"
    rm -f "$req"
    if [ "$mode" = app ]; then
      type_into_app "$text" > "$spool/$id.out" 2>&1
      echo "rc=$?" > "$spool/$id.done"
      continue
    fi
    set -- run --provider "$provider" --text "$text" --runs-dir "$runs" --max-turns 15
    if [ "$mode" = live ]; then set -- "$@" --live --yes-live; fi
    # macOS has no timeout(1); perl's alarm ends the run at the case timeout.
    /usr/bin/perl -e 'alarm shift; exec @ARGV' "$timeout" "$py" -m freefall.cli "$@" < /dev/null > "$spool/$id.out" 2>&1
    echo "rc=$?" > "$spool/$id.done"
  done
  sleep 0.2
done
