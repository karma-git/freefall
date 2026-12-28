#!/bin/sh
# Smoke one AppImage on a fresh Linux: `make smoke-linux` runs this inside
# ubuntu:22.04 and ubuntu:24.04 containers (gate 6). It extracts the
# AppImage (no FUSE in a container), installs PipeWire's library, starts the
# AppImage's brain with the fake model, runs its client with fake capture
# and expects `ok=true`. No screen, no model, no key, loopback only.
#
#   sh smoke-appimage.sh /path/to/Freefall-x86_64.AppImage
set -eu
APPIMAGE=$1
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null
# 24.04 renamed the package (64-bit time); 22.04 has the old name.
apt-get install -y -q --no-install-recommends libpipewire-0.3-0t64 >/dev/null 2>&1 ||
  apt-get install -y -q --no-install-recommends libpipewire-0.3-0 >/dev/null
WORK=$(mktemp -d)
cd "$WORK"
"$APPIMAGE" --appimage-extract >/dev/null
export HOME="$WORK/home"
mkdir -p "$HOME"
. /etc/os-release
echo "$PRETTY_NAME, $(ldd --version | head -n 1)"
squashfs-root/AppRun brain --provider fake:demo --decider fake --stt fake: >brain.log 2>&1 &
BRAIN=$!
# `client` waits for the brain on 127.0.0.1:8765 before it starts.
status=0
squashfs-root/AppRun client --fake --text hi --seconds 20 >client.log 2>&1 || status=$?
kill "$BRAIN" 2>/dev/null || true
wait "$BRAIN" 2>/dev/null || true
tail -n 5 client.log
if [ "$status" -ne 0 ] || ! grep -q "ok=true" client.log; then
  echo "smoke: FAIL (client exit $status)"
  tail -n 20 brain.log
  exit 1
fi
echo "smoke: PASS"
