#!/bin/sh
# macOS, with a logged-in display. Shows a click-through buddy. No screen
# capture, input injection, microphone, network or model. CSV on stdout.
# Run from a clone with both commits, e.g.
#   app/scripts/bench-idle.sh 88520b2 HEAD 4 > idle.csv
set -eu
cd "$(dirname "$0")/../.."
base=$(git rev-parse --verify "${1:-origin/main}^{commit}")
candidate=$(git rev-parse --verify "${2:-HEAD}^{commit}")
pairs=${3:-4}
test "$pairs" -gt 0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for rev in "$base" "$candidate"; do
    mkdir -p "$tmp/$rev"
    git archive "$rev" app | tar -xf - -C "$tmp/$rev"
    app="$tmp/$rev/app"
    # Same stationary pointer in both temporary trees, even if the user moves.
    displays="$app/Sources/FreefallClient/Displays.swift"
    sed -i '' 's/CGEvent(source: nil)?.location ?? .zero/CGPoint(x: 120, y: 120)/' "$displays"
    grep -q 'var pointer: CGPoint { CGPoint(x: 120, y: 120) }' "$displays"
    swift build --package-path "$app" -c release -Xswiftc -enable-testing --target FreefallClient >&2
    bin="$app/.build/release"
    swiftc -O -swift-version 5 -I "$bin/Modules" app/scripts/IdleBench.swift \
        "$bin"/FreefallCore.build/*.o "$bin"/FreefallClient.build/*.o -o "$tmp/$rev/bench"
done
echo 'pair,revision,scenario,wall_s,cpu_s,count,displays'
i=1
while [ "$i" -le "$pairs" ]; do
    if [ $((i % 2)) -eq 1 ]; then set -- "$base" "$candidate"; else set -- "$candidate" "$base"; fi
    for rev do "$tmp/$rev/bench" "$i" "$rev"; done
    i=$((i + 1))
done
