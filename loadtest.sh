#!/usr/bin/env bash
# loadtest launcher for macOS and Linux: finds Python 3.10 or newer and runs
# scripts/loadtest.py with all arguments. See README "Quick start".
# Usage: ./loadtest.sh <command> [options]     ./loadtest.sh --help
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
for py in python3 python; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    exec "$py" "$ROOT/scripts/loadtest.py" "$@"
  fi
done
echo "Python 3.10 or newer is needed. Install it (macOS: brew install python), then run this again." >&2
exit 1
