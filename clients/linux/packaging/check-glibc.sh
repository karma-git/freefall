#!/bin/sh
# Refuse a Linux client that needs a newer glibc than the oldest systems we
# ship to: Ubuntu 22.04 has 2.35, Debian 12 has 2.36 (public #1899: built on
# Ubuntu 24.04, the v0.3.1 client needed GLIBC_2.39 and did not start there).
#
#   check-glibc.sh <binary> [max, default 2.35]
set -eu
BIN=$1
MAX=${2:-2.35}
# Symbol versions (-T) and the version references (-p), which also hold a
# need with no symbol of its own: GLIBC_ABI_DT_RELR (packed relocations,
# -z pack-relative-relocs) means glibc 2.36.
SYMS=$(objdump -T "$BIN")
REFS=$(objdump -p "$BIN")
case "$REFS" in *GLIBC_ABI_DT_RELR*) REFS="$REFS
GLIBC_2.36" ;; esac
NEED=$(printf '%s\n%s\n' "$SYMS" "$REFS" | grep -o 'GLIBC_[0-9][0-9.]*' | sed 's/^GLIBC_//' | sort -V | tail -n 1)
if [ -z "$NEED" ]; then
  echo "check-glibc: $BIN lists no GLIBC symbol versions (is objdump installed?)" >&2
  exit 1
fi
if [ "$(printf '%s\n%s\n' "$NEED" "$MAX" | sort -V | tail -n 1)" != "$MAX" ]; then
  echo "check-glibc: $BIN needs GLIBC_$NEED, newer than $MAX (Ubuntu 22.04): build it on Ubuntu 22.04 (clients/linux/packaging/build-appimage-22.04.sh does, in Docker)" >&2
  exit 1
fi
echo "glibc: $(basename "$BIN") needs GLIBC_$NEED at most (limit $MAX)"
