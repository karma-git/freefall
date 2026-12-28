#!/bin/sh
# Keep the newest KEEP self-test run folders (run.*) in DIR and remove the
# older ones, so build/dmg/check/ does not grow with every scripts/check_dmg.sh.
#
#   scripts/prune_check_runs.sh DIR [KEEP]      KEEP defaults to 5
#
# Only folders named run.* directly in DIR are touched (what check_dmg.sh
# makes with mktemp); files, links and other folders stay. Newest is by
# modification time.
set -eu
DIR="$1"
KEEP="${2:-5}"
case "$KEEP" in '' | *[!0-9]*) echo "KEEP must be a whole number: $KEEP" >&2; exit 2 ;; esac
[ -d "$DIR" ] || exit 0
ls -1dt "$DIR"/run.* 2>/dev/null | while IFS= read -r run; do
  [ -d "$run" ] && [ ! -L "$run" ] || continue
  if [ "$KEEP" -gt 0 ]; then KEEP=$((KEEP - 1)); continue; fi
  rm -rf -- "$run"
done
