#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
jar="${TLA2TOOLS_JAR:-/tmp/tla2tools.jar}"
if [ ! -f "$jar" ]; then
  curl -fL --retry 3 https://github.com/tlaplus/tlaplus/releases/download/v1.7.1/tla2tools.jar -o "$jar"
fi
metadir="$(mktemp -d)"
trap 'rm -rf "$metadir"' EXIT
for model in JobLifecycle AttemptFence; do
  java -XX:+UseParallelGC -cp "$jar" tlc2.TLC -workers 4 \
    -metadir "$metadir/$model" \
    -dump dot,actionlabels "$metadir/$model.dot" \
    -config "$root/docs/verification/$model.cfg" \
    "$root/docs/verification/$model.tla"
  python3 "$root/verification/check-tla-dot.py" \
    "$root/docs/verification/$model.dot" "$metadir/$model.dot"
done
