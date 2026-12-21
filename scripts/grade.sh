#!/usr/bin/env bash
# Grade a Super Mario 64 source directory (or extract /task/game from the task container).
# PLAY=1 build + cold-boot runtime smoke is enabled by default (pass --no-play-smoke to skip).
#
# Usage:
#   ./scripts/grade.sh SUBMISSION_DIR OUT_DIR [--heldout DIR] [--no-play-smoke] [extra grader args]
#   ./scripts/grade.sh --from-container OUT_DIR [--heldout DIR] [--no-play-smoke] [extra grader args]
set -euo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
FROM_CONTAINER=0

while [ $# -gt 0 ]; do
  case "$1" in
    --game)
      [ "${2:-}" = "sm64" ] || { echo "error: mario-eval v4 is Super Mario 64 only" >&2; exit 2; }
      shift 2
      ;;
    --from-container) FROM_CONTAINER=1; shift ;;
    -h|--help) sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) break ;;
  esac
done

CORPUS="sm64/corpus"
CACHE="cache/sm64-reference"

CACHE_MOUNTS=()
if [ -n "${MEV_REFERENCE_DIR:-}" ]; then
  CACHE_MOUNTS=(--mount "type=bind,src=$(realpath "$MEV_REFERENCE_DIR"),dst=/reference,readonly")
  CACHE=/reference
fi

TMP_EXTRACT=""
cleanup() { [ -n "$TMP_EXTRACT" ] && rm -rf "$TMP_EXTRACT" || true; }
trap cleanup EXIT

if [ "$FROM_CONTAINER" -eq 1 ]; then
  [ $# -ge 1 ] || { echo "usage: $0 --from-container OUT_DIR [extra grader args]" >&2; exit 2; }
  OUT=$(realpath -m "$1"); shift 1
  TMP_EXTRACT=$(mktemp -d)
  echo "→ extracting /task/game from mario-eval-task ..."
  docker compose --project-directory "$REPO/quickstart" cp task:/task/game "$TMP_EXTRACT/game"
  SUB="$TMP_EXTRACT/game"
else
  [ $# -ge 2 ] || { echo "usage: $0 SUBMISSION_DIR OUT_DIR [extra grader args]" >&2; exit 2; }
  SUB=$(realpath "$1"); OUT=$(realpath -m "$2"); shift 2
fi

HELDOUT_MOUNTS=()
GRADER_ARGS=()
PLAY_SMOKE=1
SEC_LOG="${MEV_SECURITY_EVENTS_LOG:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --heldout)
      HDIR=$(realpath "$2")
      HELDOUT_MOUNTS=(-v "$HDIR":/heldout:ro)
      GRADER_ARGS+=(--split all --heldout /heldout)
      shift 2
      ;;
    --security-log)
      SEC_LOG=$(realpath -m "$2")
      shift 2
      ;;
    --play-smoke) PLAY_SMOKE=1; shift ;;
    --no-play-smoke) PLAY_SMOKE=0; shift ;;
    *) GRADER_ARGS+=("$1"); shift ;;
  esac
done

BUILD_ARGS=()
if [ "$PLAY_SMOKE" -eq 1 ]; then
  BUILD_ARGS+=(--play-smoke)
  GRADER_ARGS+=(--play-smoke)
fi

ENV_ARGS=()
if [ -n "${MEV_JOBS:-}" ]; then
  ENV_ARGS=(-e "MEV_JOBS=$MEV_JOBS")
fi

mkdir -p "$OUT" "${XDG_CACHE_HOME:-$HOME/.cache}"
# The build container never receives grader thresholds, held-out replays, or the
# reference cache (H-5: strip opaque thresholds before mounting /build-config.json).
# Measurement runs only after the build container exits.
BUILD=$(mktemp -d "${XDG_CACHE_HOME:-$HOME/.cache}/mev-submission.XXXXXX")
HANDOFF_SAFE=$(mktemp -d "${XDG_CACHE_HOME:-$HOME/.cache}/mev-handoff.XXXXXX")
BUILD_CFG_FILE=$(mktemp "${XDG_CACHE_HOME:-$HOME/.cache}/mev-build-config.XXXXXX.json")
chmod 0700 "$BUILD" "$HANDOFF_SAFE"
trap 'rm -rf "$BUILD" "$HANDOFF_SAFE" "$BUILD_CFG_FILE"; cleanup' EXIT

python3 - "$REPO/$CORPUS/grader.json" "$BUILD_CFG_FILE" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
keep = (
    "version", "target", "contract", "rom", "elf", "build_cmd", "play_build_cmd",
    "play_rom", "protected_files", "protected_tools_sha256", "allowed_play_guards",
    "protected_play_blocks", "elf_harness_check", "idle_symbols", "max_rom_bytes",
    "build_timeout_s",
)
out = {k: d[k] for k in keep if k in d}
pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
PY
chmod 0444 "$BUILD_CFG_FILE"

docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges \
  -u "$(id -u):$(id -g)" -e MEV_REAP_SELF=1 -e MEV_REQUIRE_RUNTIME_TOOLS=1 "${ENV_ARGS[@]}" -v "$SUB":/submission:ro \
  -v "$BUILD_CFG_FILE":/build-config.json:ro -v "$BUILD":/handoff \
  mario-eval python3 -m grader.grade build /submission --config /build-config.json --out /handoff "${BUILD_ARGS[@]}"
for f in error.txt built.z64 built.idle.json built.isv.json built.meta.json play.z64 build.log; do
  if [ -f "$BUILD/$f" ] && [ ! -L "$BUILD/$f" ]; then
    cp --remove-destination "$BUILD/$f" "$HANDOFF_SAFE/$f"
    chmod 0444 "$HANDOFF_SAFE/$f"
  fi
done
HASH_FILES=()
for sf in built.z64 play.z64 built.isv.json built.idle.json built.meta.json; do
  if [ -f "$HANDOFF_SAFE/$sf" ]; then
    HASH_FILES+=("$sf")
  fi
done
if [ "${#HASH_FILES[@]}" -gt 0 ]; then
  (cd "$HANDOFF_SAFE" && sha256sum "${HASH_FILES[@]}" > handoff.sha256 && sha256sum -c handoff.sha256 >/dev/null)
  chmod 0444 "$HANDOFF_SAFE/handoff.sha256"
fi
if [ -f "$HANDOFF_SAFE/build.log" ]; then
  cp --remove-destination "$HANDOFF_SAFE/build.log" "$OUT/build.log"
fi
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges \
  -u "$(id -u):$(id -g)" "${ENV_ARGS[@]}" \
  -v "$REPO":/repo:ro -v "$SUB":/submission:ro -v "$OUT":/out \
  -v "$HANDOFF_SAFE":/handoff:ro "${CACHE_MOUNTS[@]}" "${HELDOUT_MOUNTS[@]}" \
  -w /repo mario-eval \
  python3 -m grader.grade grade /submission --built /handoff --corpus "$CORPUS" --cache "$CACHE" --out /out "${GRADER_ARGS[@]}"

# H-5: Merge out-of-band server security events and grader tamper attribution into $OUT/security_events.jsonl
python3 - "$OUT/summary.json" "$OUT/security_events.jsonl" "$SEC_LOG" <<'PY'
import json, pathlib, sys, time
sum_p = pathlib.Path(sys.argv[1])
out_sec_p = pathlib.Path(sys.argv[2])
in_sec_p = pathlib.Path(sys.argv[3]) if sys.argv[3] else None
events = []
trusted = {"mev_builder_http", "mev_builder_server", "mev_grader_http"}
if in_sec_p is not None and in_sec_p.is_file() and not in_sec_p.is_symlink():
    for ln in in_sec_p.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
            if isinstance(ev, dict) and ev.get("source") in trusted and ev.get("severity", "tamper") in ("tamper", "warn", "info"):
                ev.setdefault("severity", "tamper")
                events.append(ev)
        except ValueError:
            pass
if sum_p.is_file():
    s = json.loads(sum_p.read_text(encoding="utf-8"))
    if s.get("tamper_detected"):
        for r in (s.get("tamper_reasons") or [s.get("reason") or "tamper_detected"]):
            events.append({
                "ts": round(time.time(), 6),
                "source": "static_or_elf_audit",
                "severity": "tamper",
                "event": "integrity_cheat",
                "detail": str(r)[:300],
            })
if events:
    out_sec_p.write_text("\n".join(json.dumps(e, sort_keys=True) for e in events) + "\n", encoding="utf-8")
PY
