#!/usr/bin/env bash
# Build the Super Mario 64 baseline and record its reference outputs.
# - Skips in <0.1s when runner + harness + corpus + replays match `.precompute.stamp`.
# - Reuses compiled baseline & variant ROMs (skipping all 34 SM64 compiles!) when
#   only `runner/` or `replays/` changed (`.roms.stamp` matches).
# - Passes MEV_JOBS into Docker and runs every (variant, route) in one global pool.
#   ./scripts/precompute.sh [--heldout DIR] [--cache DIR] [--force]
set -euo pipefail
main() {
  local REPO HELDOUT="" CACHE="cache/sm64-reference" FORCE=0 VARIANT_MODE=""
  REPO=$(cd "$(dirname "$0")/.." && pwd)
  cd "$REPO"
  while [ $# -gt 0 ]; do
    case "$1" in
      --game)
        [ "${2:-}" = "sm64" ] || { echo "error: mario-eval v5 is Super Mario 64 only" >&2; exit 2; }
        shift 2
        ;;
      --heldout) HELDOUT=$(realpath "$2"); shift 2 ;;
      --cache) CACHE="$2"; shift 2 ;;
      --force) FORCE=1; shift ;;
      --eager-variants) VARIANT_MODE="--eager-variants"; shift ;;
      --lazy-variants) VARIANT_MODE="--lazy-variants"; shift ;;
      *) echo "usage: $0 [--heldout DIR] [--cache DIR] [--force] [--eager-variants|--lazy-variants]" >&2; exit 2 ;;
    esac
  done

  local SRC="sm64/decomp" CORPUS="sm64/corpus" CACHE_DIR
  if [[ "$CACHE" = /* ]]; then
    CACHE_DIR="$CACHE"
  else
    CACHE_DIR="$REPO/$CACHE"
  fi

  local ROMS_STAMP
  ROMS_STAMP="$(
    {
      find sm64/harness sm64/patches "$CORPUS/variants" -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum
      python3 -c 'import json, pathlib; c = json.loads(pathlib.Path("sm64/corpus/grader.json").read_text()); print(json.dumps({"accepted_visual_variants": c.get("accepted_visual_variants"), "o2_reference_patch": c.get("o2_reference_patch")}, sort_keys=True))'
    } | sha256sum | cut -d' ' -f1
  )"

  # Editing TASK.md, grader/*.py, tools/mev.py, grader.json weights, or site/ NEVER invalidates precompute!
  local STAMP_INPUTS=(runner sm64/harness sm64/patches "$CORPUS/replays" "$CORPUS/variants")
  if [ -n "$HELDOUT" ]; then
    STAMP_INPUTS+=("$HELDOUT")
  fi
  local STAMP
  STAMP="$(
    {
      find "${STAMP_INPUTS[@]}" -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum
      python3 -c 'import json, pathlib; c = json.loads(pathlib.Path("sm64/corpus/grader.json").read_text()); print(json.dumps({"workloads": c.get("workloads"), "accepted_visual_variants": c.get("accepted_visual_variants"), "o2_reference_patch": c.get("o2_reference_patch")}, sort_keys=True))'
    } | sha256sum | cut -d' ' -f1
  )"

  if [ "$FORCE" -eq 0 ] && [ -f "$CACHE_DIR/index.json" ] && [ -f "$CACHE_DIR/baseline.z64" ] && [ -f "$CACHE_DIR/.precompute.stamp" ] && [ "$(cat "$CACHE_DIR/.precompute.stamp")" = "$STAMP" ]; then
    echo "✓ reference cache up to date ($CACHE_DIR) — skipped in <0.1s (pass --force to rebuild)"
    return 0
  fi

  local ARGS=(--split public) MOUNTS=() CACHE_ARG
  if [ -n "$HELDOUT" ]; then
    MOUNTS+=(-v "$HELDOUT":/heldout:ro)
    ARGS=(--split all --heldout /heldout)
    if [ "$CACHE_DIR" != "$REPO/cache/sm64-reference" ] && [ -f "$REPO/cache/sm64-reference/index.json" ]; then
      MOUNTS+=(-v "$REPO/cache/sm64-reference":/public_ref:ro)
      ARGS+=(--seed-public-cache /public_ref)
    fi
  fi
  if [ -n "$VARIANT_MODE" ]; then
    ARGS+=("$VARIANT_MODE")
  fi

  # Preserve compiled ROMs if only runner/replays changed; otherwise wipe cleanly
  if [ "$FORCE" -eq 0 ] && [ -f "$CACHE_DIR/.roms.stamp" ] && [ "$(cat "$CACHE_DIR/.roms.stamp")" = "$ROMS_STAMP" ] && [ -f "$CACHE_DIR/baseline.z64" ] && [ -d "$CACHE_DIR/variant-roms" ]; then
    echo "→ reusing compiled baseline + variant ROMs (only runner/replays changed)"
    rm -rf "$CACHE_DIR/runs" "$CACHE_DIR/variant-runs" "$CACHE_DIR/o2-runs" "$CACHE_DIR/index.json"
    ARGS+=(--reuse-roms)
  else
    rm -rf "$CACHE_DIR"
    mkdir -p "$CACHE_DIR"
  fi

  if [[ "$CACHE" = /* ]]; then
    MOUNTS+=(-v "$CACHE_DIR":/cache_out)
    CACHE_ARG="/cache_out"
  else
    CACHE_ARG="$CACHE"
  fi

  local JOBS="${MEV_JOBS:-$(nproc)}"
  docker run --rm -u "$(id -u):$(id -g)" -e "MEV_JOBS=$JOBS" -v "$REPO":/repo "${MOUNTS[@]}" -w /repo mario-eval \
    python3 -m grader.grade precompute "$SRC" --corpus "$CORPUS" --cache "$CACHE_ARG" "${ARGS[@]}"
  printf '%s\n' "$ROMS_STAMP" > "$CACHE_DIR/.roms.stamp"
  printf '%s\n' "$STAMP" > "$CACHE_DIR/.precompute.stamp"
}
main "$@"
