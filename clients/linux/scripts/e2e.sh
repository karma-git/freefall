#!/usr/bin/env bash
# Linux end-to-end test of the real backends: Xvfb, a private session bus,
# at-spi2-core and two GTK fixture windows (the target, and another app
# stacked over it), plus an optional Qt entry. Runs on Linux only
# (CI: ubuntu-latest). Nothing on a real screen is captured or touched: each
# run starts its own display.
#
# Ubuntu packages:
#   sudo apt-get install -y xvfb at-spi2-core dbus dbus-x11 python3-gi gir1.2-gtk-3.0
# Also test a Qt 6 entry: install python3-pyqt6 and qt6-qpa-plugins, then
# run FREEFALL_QT_E2E=1 make e2e-linux.
# For the Chrome focus test alone, install google-chrome and xdotool and
# run FREEFALL_CHROME_E2E=1 clients/linux/scripts/e2e.sh.
#
# Set FREEFALL_PYTHON to a Python with the brain installed to also run the
# whole client against the brain with the scripted fake model.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
# The fixture needs PyGObject, which the distribution's Python has.
FIXTURE_PYTHON=${FIXTURE_PYTHON:-/usr/bin/python3}

if [ "$(uname -s)" != "Linux" ]; then
  echo "e2e.sh runs on Linux only" >&2
  exit 2
fi

# Re-run inside a private D-Bus session so nothing reaches the user's bus.
if [ -z "${FREEFALL_E2E_INNER:-}" ]; then
  exec env FREEFALL_E2E_INNER=1 dbus-run-session -- "$0" "$@"
fi

mkdir -p "$ROOT/.scratch"
SCRATCH=$(mktemp -d "$ROOT/.scratch/linux-e2e.XXXXXXXX")
PIDS=()
CHROME_PID=""
cleanup() {
  local result=$?
  # Let Chrome finish writing its disposable profile before closing Xvfb.
  if [ -n "$CHROME_PID" ]; then
    kill "$CHROME_PID" 2>/dev/null || true
    wait "$CHROME_PID" 2>/dev/null || true
  fi
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null || true; done
  for p in "${PIDS[@]}"; do wait "$p" 2>/dev/null || true; done
  if [ "$result" -eq 0 ]; then
    rm -rf -- "$SCRATCH"
  else
    printf 'Xvfb test logs kept in %s\n' "$SCRATCH" >&2
  fi
}
trap cleanup EXIT

# Xvfb selects an unused display and writes the number once it is ready.
Xvfb -displayfd 3 -screen 0 1280x800x24 -nolisten tcp +extension COMPOSITE +extension RANDR \
  3>"$SCRATCH/display" >"$SCRATCH/xvfb.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 100); do
  [ -s "$SCRATCH/display" ] && break
  kill -0 "${PIDS[0]}" 2>/dev/null || break
  sleep 0.05
done
if ! read -r DISPLAY_NUM <"$SCRATCH/display" || [[ ! "$DISPLAY_NUM" =~ ^[0-9]+$ ]]; then
  echo "Xvfb did not report a display" >&2
  cat "$SCRATCH/xvfb.log" >&2
  exit 1
fi
printf 'Xvfb ready on display :%s\n' "$DISPLAY_NUM"
export DISPLAY=":$DISPLAY_NUM"
unset AT_SPI_BUS_ADDRESS  # Use the private bus, even when launched from a desktop.
# Run from a Wayland desktop, the inherited session would win: GTK would open
# the fixtures on the real screen, and the client would pick the Wayland
# portal. Make the virtual X server the only display.
unset WAYLAND_DISPLAY
export XDG_SESSION_TYPE=x11 GDK_BACKEND=x11

# The accessibility bus (at-spi2-core). The registry daemon starts on demand.
LAUNCHER=""
for c in /usr/libexec/at-spi-bus-launcher /usr/lib/at-spi2-core/at-spi-bus-launcher /usr/lib/at-spi-bus-launcher; do
  [ -x "$c" ] && LAUNCHER="$c" && break
done
if [ -z "$LAUNCHER" ]; then
  echo "at-spi-bus-launcher not found: install at-spi2-core" >&2
  exit 2
fi
"$LAUNCHER" --launch-immediately >"$SCRATCH/atspi.log" 2>&1 &
PIDS+=($!)
export NO_AT_BRIDGE=0 GTK_A11Y=atspi
sleep 0.5

start_fixture() { # toolkit status [args ...]
  local toolkit=$1 status=$2
  shift 2
  "$FIXTURE_PYTHON" "$ROOT/clients/linux/fixtures/${toolkit}_fixture.py" "$status" "$@" >"$status.log" 2>&1 &
  local pid=$!
  PIDS+=("$pid")
  for _ in $(seq 200); do
    [ -s "$status" ] && return 0
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.05
  done
  echo "fixture $status did not start:" >&2
  cat "$status.log" >&2
  exit 1
}

start_fixture gtk "$SCRATCH/target.json" --name freefall-fixture --color '#2050c0' --at 100 100
start_fixture gtk "$SCRATCH/other.json" --name freefall-other --color '#e02020' --at 300 200
test_args=()
if [ "${FREEFALL_CHROME_E2E:-0}" = 1 ]; then
  echo '<title>FocusFixture</title><input aria-label="Search" autofocus>' >"$SCRATCH/focus.html"
  ACCESSIBILITY_ENABLED=1 google-chrome --ozone-platform=x11 --force-renderer-accessibility \
    --no-first-run --no-default-browser-check --disable-background-networking --password-store=basic \
    --user-data-dir="$SCRATCH/profile" --app="file://$SCRATCH/focus.html" >"$SCRATCH/chrome.log" 2>&1 &
  CHROME_PID=$!
  export FREEFALL_CHROME_PID=$CHROME_PID
  test_args+=(--ignored --exact chromium_focus)
elif [ "${FREEFALL_QT_E2E:-0}" = 1 ]; then
  export FREEFALL_QT_STATUS="$SCRATCH/qt.json"
  QT_QPA_PLATFORM=xcb QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 start_fixture qt "$FREEFALL_QT_STATUS"
  test_args+=(--include-ignored --test-threads=1)
fi
sleep 0.5

export FREEFALL_LINUX_E2E=1
export FREEFALL_FIXTURE_STATUS="$SCRATCH/target.json"
export FREEFALL_OTHER_STATUS="$SCRATCH/other.json"
cargo test --locked --manifest-path "$ROOT/clients/Cargo.toml" -p freefall-linux --test xvfb_e2e -- --nocapture "${test_args[@]}"
