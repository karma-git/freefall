#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../../.." && pwd)"
CFG_DIR="${HOME}/.config/freefall"
ENV_FILE="${CFG_DIR}/env"
TOKEN_FILE="${CFG_DIR}/owner-token"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

PORT="${FREEFALL_PORT:-18765}"
SECONDS_LIMIT="${FREEFALL_SECONDS:-240}"
MAX_TURNS="${FREEFALL_MAX_TURNS:-20}"
MAX_SECONDS="${FREEFALL_MAX_SECONDS:-300}"
MAX_WIDTH="${FREEFALL_MAX_WIDTH:-1280}"
TASK="${*:-}"

if [ -z "$TASK" ]; then
  read -r -p "Task for Freefall: " TASK
fi
if [ -z "$TASK" ]; then
  echo "usage: freefall-drive \"<task description>\"" >&2
  exit 2
fi

RELEASE_BIN="${REPO_ROOT}/clients/target/release/freefall-linux"
DEBUG_BIN="${REPO_ROOT}/clients/target/debug/freefall-linux"
if [ -x "$RELEASE_BIN" ]; then
  BIN="$RELEASE_BIN"
elif [ -x "$DEBUG_BIN" ]; then
  BIN="$DEBUG_BIN"
else
  echo "Building freefall-linux (release)..."
  cargo build --locked --release --manifest-path "${REPO_ROOT}/clients/Cargo.toml" -p freefall-linux --features pipewire --bin freefall-linux
  BIN="$RELEASE_BIN"
fi

mkdir -p "$CFG_DIR"
chmod 700 "$CFG_DIR"
if [ ! -s "$TOKEN_FILE" ]; then
  umask 077
  "${REPO_ROOT}/.venv/bin/python" -c 'import secrets; print(secrets.token_hex(32))' >"$TOKEN_FILE"
fi
export FREEFALL_OWNER_TOKEN
FREEFALL_OWNER_TOKEN="$(<"$TOKEN_FILE")"
export FREEFALL_OWNER_BRAIN="ws://127.0.0.1:${PORT}/v1/session"
export FREEFALL_MAX_TURNS="$MAX_TURNS"
export FREEFALL_MAX_SECONDS="$MAX_SECONDS"
if [ -z "${FREEFALL_WAYLAND_CAPTURE:-}" ]; then
  case "${XDG_CURRENT_DESKTOP:-}" in
    *COSMIC*|*GNOME*|*KDE*) FREEFALL_WAYLAND_CAPTURE="portal" ;;
    *) FREEFALL_WAYLAND_CAPTURE="wlr" ;;
  esac
fi
export FREEFALL_WAYLAND_CAPTURE

BRAIN_LOG="/tmp/freefall-drive-brain-${PORT}.log"
# Reuse a warm brain server on $PORT so consecutive tasks start immediately.
if ! ss -ltn | grep -q ":${PORT} "; then
  SERVE_ARGS=(serve --host 127.0.0.1 --port "$PORT")
  if [ -n "${FREEFALL_PROVIDER:-}" ]; then
    SERVE_ARGS+=(--provider "$FREEFALL_PROVIDER")
  fi
  if [ -n "${FREEFALL_DECIDER:-}" ]; then
    SERVE_ARGS+=(--decider "$FREEFALL_DECIDER")
  fi
  setsid "${REPO_ROOT}/.venv/bin/freefall" "${SERVE_ARGS[@]}" >"$BRAIN_LOG" 2>&1 < /dev/null &
  for _ in $(seq 1 120); do
    if ss -ltn | grep -q ":${PORT} "; then
      break
    fi
    sleep 0.05
  done
  if ! ss -ltn | grep -q ":${PORT} "; then
    echo "Failed to start Freefall brain on port ${PORT}. See ${BRAIN_LOG}:" >&2
    cat "$BRAIN_LOG" >&2
    exit 1
  fi
fi

"$BIN" \
  --brain "$FREEFALL_OWNER_BRAIN" \
  --mode drive \
  --yes \
  --max-width "$MAX_WIDTH" \
  --seconds "$SECONDS_LIMIT" \
  --text "$TASK"
