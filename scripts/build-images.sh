#!/usr/bin/env bash
# Fast parallel image builder for Mario Eval v5.
#
# Architecture (eblog.fly.dev/fastdocker / BuildKit layer-pinning principles):
#   - Heavy bases (toolchain, runner w/ ccache, mario-eval-base w/ _fast_video.so,
#     mario-eval-task-base w/ SM64+assets, mario-eval-builder-base, mario-eval-grader-base
#     w/ 500 MB public reference) are cached separately and NEVER rebuilt on Python/doc edits.
#   - Leaf images (mario-eval, mario-eval-task, mario-eval-builder, mario-eval-grader,
#     mario-eval-proxy) are zero-RUN ~200-350 KB COPY layers built IN PARALLEL.
#   - Typical rebuild after editing grader/*.py or tools/*.py: <1.0s!
#   - No-op check when nothing changed: ~0.2s!
#
# Usage:
#   ./scripts/build-images.sh [--no-task] [--force]
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$PWD"
NO_TASK=0
FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --game)
      [ "${2:-}" = "sm64" ] || { echo "error: mario-eval v5 is Super Mario 64 only (--game sm64)" >&2; exit 2; }
      shift 2
      ;;
    --no-task) NO_TASK=1; shift ;;
    --force) FORCE=1; shift ;;
    *) echo "usage: $0 [--no-task] [--force]" >&2; exit 2 ;;
  esac
done

export DOCKER_BUILDKIT=1

dir_hash() {
  find "$@" -type f ! -name '*.so' ! -path '*/__pycache__/*' -print0 \
    | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
}

img_label() {
  docker image inspect -f "{{ index .Config.Labels \"$2\" }}" "$1:latest" 2>/dev/null || true
}

img_id() {
  docker image inspect -f '{{.Id}}' "$1:latest" 2>/dev/null || true
}

# 1. Toolchain & Runner (independent -> run in parallel if either is stale!)
TC_HASH="$(dir_hash toolchain)"
RN_HASH="$(dir_hash runner)"
PIDS=()

if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-toolchain:latest >/dev/null 2>&1 || { [ -n "$(img_label mario-eval-toolchain mev.src_hash)" ] && [ "$(img_label mario-eval-toolchain mev.src_hash)" != "$TC_HASH" ]; }; then
  (docker build --provenance=false --sbom=false --label "mev.src_hash=$TC_HASH" -t mario-eval-toolchain toolchain) &
  PIDS+=($!)
elif [ -z "$(img_label mario-eval-toolchain mev.src_hash)" ]; then
  printf 'FROM mario-eval-toolchain:latest\nLABEL mev.src_hash="%s"\n' "$TC_HASH" | docker build --provenance=false --sbom=false -q -t mario-eval-toolchain - >/dev/null
fi

if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-runner:latest >/dev/null 2>&1 || { [ -n "$(img_label mario-eval-runner mev.src_hash)" ] && [ "$(img_label mario-eval-runner mev.src_hash)" != "$RN_HASH" ]; }; then
  (docker build --provenance=false --sbom=false --label "mev.src_hash=$RN_HASH" -t mario-eval-runner runner) &
  PIDS+=($!)
elif [ -z "$(img_label mario-eval-runner mev.src_hash)" ]; then
  printf 'FROM mario-eval-runner:latest\nLABEL mev.src_hash="%s"\n' "$RN_HASH" | docker build --provenance=false --sbom=false -q -t mario-eval-runner - >/dev/null
fi

for pid in "${PIDS[@]}"; do wait "$pid"; done

# 2. Heavy mario-eval-base (toolchain + apt + n64run + C++ _fast_video.so)
TC_ID="$(img_id mario-eval-toolchain)"
RN_ID="$(img_id mario-eval-runner)"
GB_HASH="$(dir_hash Dockerfile.base grader/fast_video.cpp):$TC_ID:$RN_ID"
GB_CUR="$(img_label mario-eval-base mev.src_hash)"
if [ "$FORCE" -eq 1 ] || { [ "$GB_CUR" != "$GB_HASH" ] && [ "${GB_CUR#"$GB_HASH:"}" = "$GB_CUR" ]; }; then
  CTX_GB="$(mktemp -d)"
  cp -a Dockerfile.base "$CTX_GB/Dockerfile"
  mkdir -p "$CTX_GB/grader"
  cp -a grader/fast_video.cpp "$CTX_GB/grader/"
  docker build --provenance=false --sbom=false --label "mev.src_hash=$GB_HASH" -t mario-eval-base "$CTX_GB"
  rm -rf "$CTX_GB"
fi
GB_ID="$(img_id mario-eval-base)"

# 3. Sub-second leaf mario-eval (~300 KB Python + harness, zero RUN layers)
GR_HASH="$(dir_hash Dockerfile grader tools sm64/harness):$GB_ID"
build_mario_eval() {
  if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval mev.src_hash)" != "$GR_HASH" ]; then
    local CTX_GR
    CTX_GR="$(mktemp -d)"
    cp -a Dockerfile "$CTX_GR/Dockerfile"
    mkdir -p "$CTX_GR/rootfs/opt/mario-eval/grader" \
             "$CTX_GR/rootfs/opt/mario-eval/tools" \
             "$CTX_GR/rootfs/opt/mario-eval/harness"
    cp -a grader/*.py "$CTX_GR/rootfs/opt/mario-eval/grader/"
    cp -a tools/*.py "$CTX_GR/rootfs/opt/mario-eval/tools/"
    cp -a sm64/harness/mev.c sm64/harness/mev.h "$CTX_GR/rootfs/opt/mario-eval/harness/"
    chmod -R a-w,a+rX "$CTX_GR/rootfs/opt/mario-eval"
    docker build --provenance=false --sbom=false -q --label "mev.src_hash=$GR_HASH" -t mario-eval "$CTX_GR" >/dev/null
    chmod -R u+w "$CTX_GR"
    rm -rf "$CTX_GR"
  fi
}

if [ "$NO_TASK" -eq 1 ]; then
  build_mario_eval
  exit 0
fi

CORPUS_DIR="sm64/corpus"
GAME_DIR="sm64/decomp"
REF_DIR="cache/sm64-reference"
TASK_DOC="quickstart/task/TASK.md"
GAME_TITLE="Super Mario 64 US baseline"

[ -f "$REF_DIR/index.json" ] || { echo "$REF_DIR missing: run ./scripts/precompute.sh first" >&2; exit 1; }
[ -d "$GAME_DIR" ] || { echo "$GAME_DIR missing: run ./sm64/setup.sh first" >&2; exit 1; }

# 4. Heavy task-base (ONLY rebuilt when sm64/harness, sm64/patches, Dockerfile.base, or precompute reference changes)
VROMS_ARG=()
[ -d "$REF_DIR/variant-roms" ] && VROMS_ARG=("$REF_DIR/variant-roms")
BASE_HASH="$(dir_hash quickstart/task/Dockerfile.base sm64/harness sm64/patches "$REF_DIR/index.json" "${VROMS_ARG[@]}")"
if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval-task-base mev.src_hash)" != "$BASE_HASH" ]; then
  build_mario_eval
  STAGE="$REPO/cache/public-stage"
  chmod -R u+w "$STAGE" 2>/dev/null || true
  rm -rf "$STAGE"
  docker run --rm -u "$(id -u):$(id -g)" -v "$REPO":/repo -w /repo mario-eval \
    python3 -m grader.grade export-public --corpus "$CORPUS_DIR" --cache "$REF_DIR" --out cache/public-stage
  find "$STAGE" -exec touch -t 202601010000 {} +
  chmod -R a-w,a+rX "$STAGE"
  docker build --provenance=false --sbom=false --label "mev.src_hash=$BASE_HASH" -t mario-eval-task-base \
    --build-arg GAME_DIR="$GAME_DIR" \
    --build-arg GAME_TITLE="$GAME_TITLE" \
    -f quickstart/task/Dockerfile.base .
  chmod -R u+w "$STAGE"
  rm -rf "$STAGE"
fi
TB_ID="$(img_id mario-eval-task-base)"

# 4b. Refresh mario-eval-base with canonical /opt/mario-eval/runtime from mario-eval-task-base
# (hits BuildKit cache for apt/g++ layers; adds only the 0.1s 0555 root:root runtime COPY).
GB_RT_HASH="$GB_HASH:$TB_ID"
if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval-base mev.src_hash)" != "$GB_RT_HASH" ]; then
  CTX_GB="$(mktemp -d)"
  cp -a Dockerfile.base "$CTX_GB/Dockerfile"
  mkdir -p "$CTX_GB/grader"
  cp -a grader/fast_video.cpp "$CTX_GB/grader/"
  docker build --provenance=false --sbom=false --label "mev.src_hash=$GB_RT_HASH" \
    --build-arg RUNTIME_IMAGE=mario-eval-task-base:latest \
    -t mario-eval-base "$CTX_GB"
  rm -rf "$CTX_GB"
fi
GB_ID="$(img_id mario-eval-base)"
GR_HASH="$(dir_hash Dockerfile grader tools sm64/harness):$GB_ID"

# 5. Heavy sidecar bases (builder-base & grader-base) in parallel — NEVER rebuilt on Python edits!
BB_HASH="$(dir_hash quickstart/builder/Dockerfile.base):$TC_ID:$GB_ID:$TB_ID"
GSB_HASH="$(dir_hash quickstart/grader/Dockerfile.base):$GB_ID:$TB_ID"
PIDS=()

if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval-builder-base mev.src_hash)" != "$BB_HASH" ]; then
  (
    CTX_BB="$(mktemp -d)"
    cp -a quickstart/builder/Dockerfile.base "$CTX_BB/Dockerfile"
    docker build --provenance=false --sbom=false --label "mev.src_hash=$BB_HASH" -t mario-eval-builder-base "$CTX_BB"
    rm -rf "$CTX_BB"
  ) &
  PIDS+=($!)
fi

if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval-grader-base mev.src_hash)" != "$GSB_HASH" ]; then
  (
    CTX_GSB="$(mktemp -d)"
    cp -a quickstart/grader/Dockerfile.base "$CTX_GSB/Dockerfile"
    docker build --provenance=false --sbom=false --label "mev.src_hash=$GSB_HASH" -t mario-eval-grader-base "$CTX_GSB"
    rm -rf "$CTX_GSB"
  ) &
  PIDS+=($!)
fi

for pid in "${PIDS[@]}"; do wait "$pid"; done
BB_ID="$(img_id mario-eval-builder-base)"
GSB_ID="$(img_id mario-eval-grader-base)"

# 6. ALL 5 sub-second leaf images IN PARALLEL (zero RUN layers, ~200-350 KB each!)
LEAF_HASH="$(dir_hash quickstart/task/Dockerfile quickstart/task/timer.sh "$TASK_DOC" "$CORPUS_DIR/replays/public" spec tools/mev_client.py):$TB_ID"
BL_HASH="$(dir_hash quickstart/builder/Dockerfile "$CORPUS_DIR/grader.json" sm64/harness grader/grade.py grader/contract.py tools/mev_builder_server.py):$BB_ID"
GS_HASH="$(dir_hash quickstart/grader/Dockerfile "$CORPUS_DIR/grader.json" "$CORPUS_DIR/replays/public" grader tools/mev.py tools/mev_grader_server.py tools/symbolize.py):$GSB_ID"
PX_HASH="$(dir_hash quickstart/proxy)"

PIDS=()

# 6a. mario-eval leaf
(build_mario_eval) &
PIDS+=($!)

# 6b. mario-eval-task leaf
if [ "$FORCE" -eq 1 ] || [ "$(img_label mario-eval-task mev.src_hash)" != "$LEAF_HASH" ]; then
  (
    (cd spec/n64brew && sha256sum -c SHA256SUMS >/dev/null)
    CTX_LF="$(mktemp -d)"
    cp -a quickstart/task/Dockerfile "$CTX_LF/Dockerfile"
    mkdir -p "$CTX_LF/rootfs/opt/mario-eval/corpus/replays" \
             "$CTX_LF/rootfs/task/spec" \
             "$CTX_LF/rootfs/usr/local/bin"
    chmod 0755 "$CTX_LF/rootfs/task" "$CTX_LF/rootfs/task/spec"
    cp -a "$CORPUS_DIR/replays/public" "$CTX_LF/rootfs/opt/mario-eval/corpus/replays/public"
    chmod -R a-w,a+rX "$CTX_LF/rootfs/opt/mario-eval/corpus"
    cp -a spec/n64brew "$CTX_LF/rootfs/task/spec/n64brew"
    cp -a spec/MEASUREMENT.md "$CTX_LF/rootfs/task/spec/MEASUREMENT.md"
    chmod -R a-w,a+rX "$CTX_LF/rootfs/task/spec"
    cp -a "$TASK_DOC" "$CTX_LF/rootfs/task/TASK.md"
    chmod 0444 "$CTX_LF/rootfs/task/TASK.md" "$CTX_LF/rootfs/task/spec/MEASUREMENT.md"
    if [ -f quickstart/task/timer.sh ]; then
      cp -a quickstart/task/timer.sh "$CTX_LF/rootfs/task/timer.sh"
      cp -a quickstart/task/timer.sh "$CTX_LF/rootfs/usr/local/bin/timer"
      chmod 0555 "$CTX_LF/rootfs/task/timer.sh" "$CTX_LF/rootfs/usr/local/bin/timer"
    fi
    cp -a tools/mev_client.py "$CTX_LF/rootfs/usr/local/bin/mev"
    chmod 0755 "$CTX_LF/rootfs/usr/local/bin/mev"
    docker build --provenance=false --sbom=false -q --label "mev.src_hash=$LEAF_HASH" -t mario-eval-task "$CTX_LF" >/dev/null
    chmod -R u+w "$CTX_LF"
    rm -rf "$CTX_LF"
  ) &
  PIDS+=($!)
fi

# 6c. mario-eval-builder leaf (secret-free: ONLY build-config.json, canonical mev.{c,h}, grade.py, mev_builder_server.py)
if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-builder:latest >/dev/null 2>&1 || [ "$(img_label mario-eval-builder mev.src_hash)" != "$BL_HASH" ]; then
  (
    CTX_BL="$(mktemp -d)"
    cp -a quickstart/builder/Dockerfile "$CTX_BL/Dockerfile"
    mkdir -p "$CTX_BL/rootfs/opt/mario-eval/grader" \
             "$CTX_BL/rootfs/opt/mario-eval/tools" \
             "$CTX_BL/rootfs/opt/mario-eval/harness"
    cp -a grader/grade.py grader/contract.py grader/__init__.py "$CTX_BL/rootfs/opt/mario-eval/grader/"
    cp -a tools/mev_builder_server.py "$CTX_BL/rootfs/opt/mario-eval/tools/"
    cp -a sm64/harness/mev.c sm64/harness/mev.h "$CTX_BL/rootfs/opt/mario-eval/harness/"
    python3 - "$CORPUS_DIR/grader.json" "$CTX_BL/rootfs/opt/mario-eval/build-config.json" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text())
keep = (
    "version", "target", "contract", "rom", "elf", "build_cmd", "play_build_cmd",
    "play_rom", "protected_files", "protected_tools_sha256", "allowed_play_guards",
    "protected_play_blocks", "elf_harness_check", "idle_symbols", "max_rom_bytes",
    "build_timeout_s",
)
out = {k: d[k] for k in keep if k in d}
pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=2) + "\n")
PY
    chmod -R a-w,a+rX "$CTX_BL/rootfs/opt/mario-eval"
    docker build --provenance=false --sbom=false -q --label "mev.src_hash=$BL_HASH" -t mario-eval-builder "$CTX_BL" >/dev/null
    chmod -R u+w "$CTX_BL"
    rm -rf "$CTX_BL"
  ) &
  PIDS+=($!)
fi

# 6d. mario-eval-grader leaf (inherits cached 500 MB reference from mario-eval-grader-base!)
if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-grader:latest >/dev/null 2>&1 || [ "$(img_label mario-eval-grader mev.src_hash)" != "$GS_HASH" ]; then
  (
    CTX_GS="$(mktemp -d)"
    cp -a quickstart/grader/Dockerfile "$CTX_GS/Dockerfile"
    mkdir -p "$CTX_GS/rootfs/opt/mario-eval/grader" \
             "$CTX_GS/rootfs/opt/mario-eval/tools" \
             "$CTX_GS/rootfs/opt/mario-eval/corpus/replays"
    cp -a grader/*.py "$CTX_GS/rootfs/opt/mario-eval/grader/"
    cp -a tools/*.py "$CTX_GS/rootfs/opt/mario-eval/tools/"
    cp -a "$CORPUS_DIR/replays/public" "$CTX_GS/rootfs/opt/mario-eval/corpus/replays/public"
    python3 - "$CORPUS_DIR/grader.json" "$CTX_GS/rootfs/opt/mario-eval/corpus/grader.json" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text())
d.pop("o2_reference_patch", None)
for v in d.get("accepted_visual_variants", []):
    v.pop("policy", None)
pathlib.Path(sys.argv[2]).write_text(json.dumps(d, indent=2) + "\n")
PY
    chmod -R a-w,a+rX "$CTX_GS/rootfs/opt/mario-eval"
    docker build --provenance=false --sbom=false -q --label "mev.src_hash=$GS_HASH" -t mario-eval-grader "$CTX_GS" >/dev/null
    chmod -R u+w "$CTX_GS"
    rm -rf "$CTX_GS"
  ) &
  PIDS+=($!)
fi

# 6e. mario-eval-proxy
if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-proxy:latest >/dev/null 2>&1 || { [ -n "$(img_label mario-eval-proxy mev.src_hash)" ] && [ "$(img_label mario-eval-proxy mev.src_hash)" != "$PX_HASH" ]; }; then
  (docker build --provenance=false --sbom=false -q --label "mev.src_hash=$PX_HASH" -t mario-eval-proxy quickstart/proxy >/dev/null) &
  PIDS+=($!)
elif [ -z "$(img_label mario-eval-proxy mev.src_hash)" ]; then
  printf 'FROM mario-eval-proxy:latest\nLABEL mev.src_hash="%s"\n' "$PX_HASH" | docker build --provenance=false --sbom=false -q -t mario-eval-proxy - >/dev/null
fi

for pid in "${PIDS[@]}"; do wait "$pid"; done

# 7. mario-eval-harbor-verifier (depends on mario-eval, mario-eval-builder, mario-eval-grader, mario-eval-task-base)
if [ -f quickstart/harbor-verifier/Dockerfile ] && [ -f harbor/mario-eval/tests/test.sh ]; then
  HV_HASH="$(dir_hash quickstart/harbor-verifier harbor/mario-eval/tests):$(img_id mario-eval):$(img_id mario-eval-builder):$(img_id mario-eval-grader):$TB_ID"
  if [ "$FORCE" -eq 1 ] || ! docker image inspect mario-eval-harbor-verifier:latest >/dev/null 2>&1 || [ "$(img_label mario-eval-harbor-verifier mev.src_hash)" != "$HV_HASH" ]; then
    docker build --provenance=false --sbom=false -q \
      --label "mev.src_hash=$HV_HASH" \
      -f quickstart/harbor-verifier/Dockerfile \
      -t mario-eval-harbor-verifier . >/dev/null
  fi
fi
