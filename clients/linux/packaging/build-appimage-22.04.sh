#!/bin/sh
# Build Freefall-x86_64.AppImage on Ubuntu 22.04 from any x86_64 Linux host
# with Docker. The client links against the build system's glibc, and
# 22.04's 2.35 is the oldest we ship to, so build-appimage.sh refuses a
# client built on anything newer (check-glibc.sh). The release job runs
# build-appimage.sh on an ubuntu-22.04 runner; CI's linux-e2e job (on
# ubuntu-latest, whose GTK the AT-SPI test needs) and developers on newer
# systems build in this container instead.
#
#   RUST_TOOLCHAIN=1.98.1 clients/linux/packaging/build-appimage-22.04.sh
#
# Needs Docker (DOCKER=... to run it another way, such as "sudo docker").
# rustup-init is pinned by SHA-256; rustup checks the toolchain it fetches.
# Output: .scratch/appimage/Freefall-x86_64.AppImage, owned by the caller.
set -eu
ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
DOCKER=${DOCKER:-docker}
: "${RUST_TOOLCHAIN:?set RUST_TOOLCHAIN to the pinned toolchain (env in .github/workflows/ci.yml)}"
# The image by digest (the 22.04 tag moves with every Ubuntu update).
IMAGE=ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f
RUSTUP="https://static.rust-lang.org/rustup/archive/1.29.4/x86_64-unknown-linux-gnu/rustup-init|dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13"
# shellcheck disable=SC2086
$DOCKER run --rm -v "$ROOT":/w/freefall -w /w/freefall -e HOME=/w/build-home -e RUST_TOOLCHAIN="$RUST_TOOLCHAIN" \
  -e RUSTUP="$RUSTUP" -e OWNER="$(id -u):$(id -g)" "$IMAGE" bash -c '
  set -euo pipefail
  mkdir -p "$HOME"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get install -y -q --no-install-recommends ca-certificates curl build-essential pkg-config clang \
    libclang-dev libpipewire-0.3-dev file binutils >/dev/null
  url=${RUSTUP%%|*}
  curl --fail --location --proto "=https" --silent --show-error -o "$HOME/rustup-init" "$url"
  echo "${RUSTUP##*|}  $HOME/rustup-init" | sha256sum --check --status || { echo "rustup-init checksum mismatch" >&2; exit 1; }
  chmod +x "$HOME/rustup-init"
  "$HOME/rustup-init" -y -q --profile minimal --no-modify-path --default-toolchain "$RUST_TOOLCHAIN" >/dev/null
  . "$HOME/.cargo/env"
  status=0
  clients/linux/packaging/build-appimage.sh || status=$?
  chown -R "$OWNER" .scratch/appimage 2>/dev/null || true
  exit "$status"
'
