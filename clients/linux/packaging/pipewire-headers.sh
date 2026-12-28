#!/bin/sh
# PipeWire 1.0 headers for building the client on an older system (the
# AppImage builds on Ubuntu 22.04 for its glibc: the release runner, or
# build-appimage-22.04.sh in Docker;
# 22.04's PipeWire 0.3.48 headers lack spa_video_info_raw.flags, which
# libspa-rs 0.9 needs).
#
# Only headers come from here: Ubuntu 24.04's libpipewire-0.3-dev and
# libspa-0.2-dev 1.0.5-1, pinned by SHA-256. The client still links against
# this system's libpipewire-0.3.so (its -dev package must be installed), so a
# function the older library lacks fails the link instead of the user's run.
#
#   pipewire-headers.sh <dir>   prints the folder to put first in
#                               PKG_CONFIG_PATH, or nothing when this
#                               system's headers are new enough
#
# Needs pkg-config, and for old headers curl, sha256sum and dpkg-deb.
set -eu
DIR=${1:?usage: pipewire-headers.sh <dir>}
BASE=https://archive.ubuntu.com/ubuntu/pool/main/p/pipewire
DEBS="libpipewire-0.3-dev_1.0.5-1_amd64.deb c0b34ed6a34391a94c0711966dbea9b6b5a98758d88813824c05d6662e0b60c9
libspa-0.2-dev_1.0.5-1_amd64.deb 6c99d162e23e13cacf8bc3edc312c60545281078398e52e34dc5ebb4209649dc"
# Both fail here when the -dev packages are missing.
VERSION=$(pkg-config --modversion libpipewire-0.3)
RAW="$(pkg-config --variable=includedir libspa-0.2)/spa-0.2/spa/param/video/raw.h"
if grep -q 'uint32_t flags' "$RAW"; then
  exit 0
fi
echo "PipeWire $VERSION headers are too old: building with the pinned 1.0.5 headers" >&2
LIBDIR=$(pkg-config --variable=libdir libpipewire-0.3)
# A fresh tree each time: nothing left over from other pins.
rm -rf "$DIR/root" "$DIR/pkgconfig"
mkdir -p "$DIR/root" "$DIR/pkgconfig"
echo "$DEBS" | while read -r deb sum; do
  if [ ! -f "$DIR/$deb" ]; then
    curl --fail --location --proto '=https' --silent --show-error -o "$DIR/$deb.part" "$BASE/$deb"
    mv "$DIR/$deb.part" "$DIR/$deb"
  fi
  if ! echo "$sum  $DIR/$deb" | sha256sum --check --status; then
    echo "checksum mismatch for $deb; deleting it" >&2
    rm -f "$DIR/$deb"
    exit 1
  fi
  dpkg-deb -x "$DIR/$deb" "$DIR/root"
done
# The 1.0 .pc files with their include folder here and the system's libdir.
for pc in libpipewire-0.3 libspa-0.2; do
  sed -e "s#^prefix=.*#prefix=$DIR/root/usr#" -e "s#^libdir=.*#libdir=$LIBDIR#" \
    "$DIR/root/usr/lib/x86_64-linux-gnu/pkgconfig/$pc.pc" >"$DIR/pkgconfig/$pc.pc"
done
echo "$DIR/pkgconfig"
