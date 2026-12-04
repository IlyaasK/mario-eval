#!/usr/bin/env bash
# Sub-second host dev verification loop for Mario Eval v5 (<0.8s warm):
#   1. Auto-compiles local grader/_fast_video.so only if fast_video.cpp changed.
#   2. Runs static integrity + negative-control + red-team + positive calibration suite.
#   3. Runs spec/doc/code threshold parity check.
#   4. Optionally builds the site (--site) or syncs Docker leaf images (--docker).
set -euo pipefail
cd "$(dirname "$0")/.."

DO_SITE=0
DO_DOCKER=0
for a in "$@"; do
  case "$a" in
    --site) DO_SITE=1 ;;
    --docker) DO_DOCKER=1 ;;
    --all) DO_SITE=1; DO_DOCKER=1 ;;
    *) echo "usage: $0 [--site] [--docker] [--all]" >&2; exit 2 ;;
  esac
done

T0=$(python3 -c 'import time; print(time.monotonic())')
if [ ! -f grader/_fast_video.so ] || [ grader/fast_video.cpp -nt grader/_fast_video.so ]; then
  g++ -O3 -std=c++20 -shared -fPIC -pthread grader/fast_video.cpp -o grader/_fast_video.so -lz
fi

python3 tests/test_v5_negative_controls.py
python3 harbor/validate_harbor.py
if [ "$DO_SITE" -eq 1 ]; then
  TMP_SITE=$(mktemp -d)
  trap 'rm -rf "$TMP_SITE"' EXIT
  python3 site/build.py "$TMP_SITE"
fi
if [ "$DO_DOCKER" -eq 1 ]; then
  ./scripts/build-images.sh
fi
python3 - "$T0" <<'PY'
import sys, time
print(f"dev-check completed in {time.monotonic() - float(sys.argv[1]):.3f}s")
PY
