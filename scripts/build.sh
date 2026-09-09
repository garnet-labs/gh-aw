#!/usr/bin/env bash
# Local only: no commits, push, workflows run, or GitHub state mutation.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
test -d .git || { echo "Run git init in this new local directory first" >&2; exit 2; }
COMPILER="${GH_AW_COMPILER:-$ROOT/.tools/linux-amd64}"
printf '%s  %s\n' \
  37faaaa95f622b910568bc878452f6036f01e951380fdfc41441944a95da43bf \
  "$COMPILER" | sha256sum -c -
python3 scripts/render.py
"$COMPILER" compile --dir generated --action-mode release \
  --action-tag bde367913adeb3132f0a171594c88a17f4b7d08c --no-check-update --json
python3 scripts/assemble.py
python3 scripts/test_replay.py
python3 scripts/verify_package.py
