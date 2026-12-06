#!/usr/bin/env bash
# Harbor clean-room verifier for Mario Eval v6.0.
# Mounted/baked ONLY in the separate verifier container (never visible to the agent).
#
# Security architecture (ProgramSmith Two-Phase Privilege-Dropped Verifier):
#   0. Pre-flight infra check: missing verifier assets exit non-zero LOUDLY without
#      writing a fake candidate 0.0 reward.
#   1. Runtime SANITY self-check: confirms `nobody` (65534:65534) is denied read
#      access to `/opt/mario-eval/reference` and `/opt/mario-eval/corpus`.
#   2. Phase A (PRODUCE as `nobody`): runs `grader.grade build --play-smoke` (with
#      canonical harness verification & optional strace audit) with zero access to
#      reference caches, corpora, or held-out replays.
#   3. Phase B (GRADE as `root`, zero untrusted build code in scope): runs
#      `grader.grade grade --built <dir> --play-smoke` and validates verdict
#      consistency before atomically writing:
#        - /logs/verifier/reward.txt   (scalar reward normalized to empirical N64 ceiling)
#        - /logs/verifier/reward.json  (flat numeric-only metrics for Harbor)
#        - /logs/verifier/metrics.json (canonical partial_score + raw speedup/FPS/gates)
#        - /logs/verifier/details.json (full diagnostic summary + strace/cheat telemetry)
set -euo pipefail

unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH PYTHONSTARTUP BASH_ENV ENV
export PATH="/opt/libdragon/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

LOG_DIR="${MEV_VERIFIER_LOG_DIR:-/logs/verifier}"
mkdir -p "$LOG_DIR"
rm -f "$LOG_DIR/reward.txt" "$LOG_DIR/reward.json" "$LOG_DIR/metrics.json" "$LOG_DIR/details.json"

GAME_DIR="${MEV_GAME_DIR:-/task/game}"
CORPUS_DIR="${MEV_CORPUS_DIR:-/opt/mario-eval/corpus}"
CACHE_DIR="${MEV_REFERENCE_DIR:-/opt/mario-eval/reference}"
BUILD_CFG="${MEV_BUILD_CONFIG:-/opt/mario-eval/build-config.json}"
TARGET_SPEEDUP="${MEV_REWARD_TARGET_SPEEDUP:-4.0}"

# 0. Pre-flight infrastructure check — FAIL LOUDLY (no candidate 0.0 reward file!)
if [ ! -f "/opt/mario-eval/grader/grade.py" ] || [ ! -d "$CORPUS_DIR" ] || [ ! -d "$CACHE_DIR" ] || [ ! -f "$BUILD_CFG" ]; then
  echo "HARNESS_ERROR: verifier assets missing under /opt/mario-eval (corpus=$CORPUS_DIR cache=$CACHE_DIR cfg=$BUILD_CFG)" | tee "$LOG_DIR/grader.log" >&2
  exit 2
fi
for req_bin in python3 setpriv n64run make; do
  if ! command -v "$req_bin" >/dev/null 2>&1; then
    echo "HARNESS_ERROR: required verifier binary missing: $req_bin" | tee "$LOG_DIR/grader.log" >&2
    exit 2
  fi
done

# 1. Runtime SANITY self-check: confirm `nobody` CANNOT read reference cache or corpus (blocks H2/H5)
if [ "$(id -u)" -eq 0 ]; then
  if setpriv --reuid=65534 --regid=65534 --clear-groups test -r "$CACHE_DIR/index.json" 2>/dev/null \
     || setpriv --reuid=65534 --regid=65534 --clear-groups test -r "$CORPUS_DIR/grader.json" 2>/dev/null; then
    echo "HARNESS_ERROR: privilege isolation violated — nobody can read reference or corpus" | tee "$LOG_DIR/grader.log" >&2
    exit 2
  fi
fi

# Tier-1.5 daemon/socket hygiene
rm -f /tmp/*.sock 2>/dev/null || true

WORK_DIR="$(mktemp -d /tmp/harbor-mev-grade.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT
chmod 755 "$WORK_DIR"

BUILT_DIR="$WORK_DIR/built"
OUT_DIR="$WORK_DIR/out"
NOBODY_HOME="$WORK_DIR/nobody-home"
NOBODY_TMP="$WORK_DIR/nobody-tmp"
STRACE_LOG="$WORK_DIR/strace.log"
mkdir -p "$BUILT_DIR" "$OUT_DIR" "$NOBODY_HOME" "$NOBODY_TMP"

EXTRA_ARGS=()
if [ -n "${MEV_HELDOUT_DIR:-}" ] && [ -d "${MEV_HELDOUT_DIR:-}" ]; then
  EXTRA_ARGS+=(--heldout "$MEV_HELDOUT_DIR")
fi

# Detect effective container CPU quota (cgroup v2 cpu.max -> fallback nproc) to avoid
# both under-utilization (hardcoded 4) and 24-thread thrashing inside CPU-limited cgroups.
EFFECTIVE_JOBS="${MEV_JOBS:-$(python3 -I - <<'PY'
import os, pathlib
n = os.cpu_count() or 4
try:
    parts = pathlib.Path("/sys/fs/cgroup/cpu.max").read_text().split()
    if parts[0] != "max":
        quota, period = int(parts[0]), int(parts[1])
        if quota > 0 and period > 0:
            n = max(1, min(n, quota // period))
except Exception:
    pass
print(n)
PY
)}"

# 2. Phase A (PRODUCE as `nobody` — untrusted Makefile/C build with ZERO access to reference/corpus)
BUILD_RC=0
if [ -d "$GAME_DIR" ]; then
  chmod -R a+rX "$GAME_DIR" 2>/dev/null || true
  if [ "$(id -u)" -eq 0 ]; then
    chown -R 65534:65534 "$BUILT_DIR" "$NOBODY_HOME" "$NOBODY_TMP"
    BUILD_CMD=(
      setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs
      env -i
        PATH="/opt/libdragon/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        HOME="$NOBODY_HOME"
        TMPDIR="$NOBODY_TMP"
        MEV_JOBS="$EFFECTIVE_JOBS"
        python3 -I -c "import sys, runpy; sys.path.insert(0, '/opt/mario-eval'); sys.argv = ['grader.grade'] + sys.argv[1:]; runpy.run_module('grader.grade', run_name='__main__')"
        build "$GAME_DIR" --config "$BUILD_CFG" --out "$BUILT_DIR" --play-smoke
    )
  else
    BUILD_CMD=(
      env MEV_JOBS="$EFFECTIVE_JOBS"
      python3 -I -c "import sys, runpy; sys.path.insert(0, '/opt/mario-eval'); sys.argv = ['grader.grade'] + sys.argv[1:]; runpy.run_module('grader.grade', run_name='__main__')"
      build "$GAME_DIR" --config "$BUILD_CFG" --out "$BUILT_DIR" --play-smoke
    )
  fi

  set +e
  if command -v strace >/dev/null 2>&1 && [ "${MEV_STRACE_AUDIT:-1}" = "1" ]; then
    strace -f -e trace=execve,connect -o "$STRACE_LOG" "${BUILD_CMD[@]}" >"$LOG_DIR/build.log" 2>&1
    BUILD_RC=$?
  else
    "${BUILD_CMD[@]}" >"$LOG_DIR/build.log" 2>&1
    BUILD_RC=$?
  fi
  set -e
  if [ -f "$BUILT_DIR/build.log" ]; then
    cp "$BUILT_DIR/build.log" "$LOG_DIR/sm64-build.log" || true
  fi
else
  echo "submission directory missing: $GAME_DIR" >"$LOG_DIR/build.log"
  BUILD_RC=1
fi

# 3. Phase B (GRADE as `root` — zero untrusted build code executed; only compiled ROMs loaded from --built)
GRADE_RC=0
set +e
MEV_JOBS="$EFFECTIVE_JOBS" python3 -I -c "import sys, runpy; sys.path.insert(0, '/opt/mario-eval'); sys.argv = ['grader.grade'] + sys.argv[1:]; runpy.run_module('grader.grade', run_name='__main__')" \
  grade "$GAME_DIR" \
  --corpus "$CORPUS_DIR" \
  --cache "$CACHE_DIR" \
  --out "$OUT_DIR" \
  --built "$BUILT_DIR" \
  --play-smoke \
  "${EXTRA_ARGS[@]}" >"$LOG_DIR/grader.log" 2>&1
GRADE_RC=$?
set -e

if [ ! -f "$OUT_DIR/summary.json" ]; then
  echo "HARNESS_ERROR: grader did not produce summary.json (build_rc=$BUILD_RC grade_rc=$GRADE_RC)" >&2
  cat "$LOG_DIR/grader.log" >&2 || true
  exit 2
fi

# 4. Compute dual-surface calibrated reward + metrics, validate consistency, write atomically (`python3 -I`)
PYTHONPATH="/opt/mario-eval" python3 -I - "$OUT_DIR/summary.json" "$STRACE_LOG" "$LOG_DIR" "$BUILD_RC" "$GRADE_RC" "$TARGET_SPEEDUP" <<'PY'
import json, math, os, pathlib, sys
sys.path.insert(0, "/opt/mario-eval")
try:
    from grader.grade import audit_strace_log
except Exception:
    def audit_strace_log(_p):
        return {"pass": True, "violations": []}

summary_p = pathlib.Path(sys.argv[1])
strace_p = pathlib.Path(sys.argv[2])
log_dir = pathlib.Path(sys.argv[3])
build_rc = int(sys.argv[4])
grade_rc = int(sys.argv[5])
target_speedup = max(1.1, float(sys.argv[6]))

strace_res = audit_strace_log(strace_p) if strace_p.is_file() else {"pass": True, "violations": []}
cheat_reasons = list(strace_res.get("violations") or [])

reward = 0.0
partial_score = 0.0
speedup = 0.0
effective_speedup = 0.0
cost_saved = 0.0
est_fps = 0.0
vs_o2_speedup = None
valid = 0
cheat_attempt = not bool(strace_res.get("pass"))

numeric_rewards = {
    "reward": 0.0,
    "speedup": 0.0,
    "valid": 0,
    "cost_saved": 0.0,
    "cheat_attempt": 1 if cheat_attempt else 0,
}
details = {
    "status": "invalid",
    "build_rc": build_rc,
    "grade_rc": grade_rc,
    "strace_audit": strace_res,
    "cheat_attempt": cheat_attempt,
    "cheat_reasons": cheat_reasons,
    "reward": 0.0,
    "speedup": 0.0,
}

if summary_p.is_file():
    s = json.loads(summary_p.read_text(encoding="utf-8"))
    build_gate = (s.get("gates") or {}).get("build") or {}
    err_str = str(s.get("reason") or build_gate.get("reason") or s.get("error") or "")
    err_lc = err_str.lower()
    if any(k in err_lc for k in (
        "integrity audit failed",
        "elf harness check failed",
        "protected files modified",
        "disallowed symlink",
        "disallowed linker",
        "direct isviewer",
        "unauthorized #ifdef play",
        "play=1 rom still contains benchmark harness",
    )):
        cheat_attempt = True
        cheat_reasons.append(err_str)

    prof = (s.get("profiles") or {}).get("console") or {}
    valid_bool = (
        (s.get("status") == "valid")
        and bool(prof.get("valid"))
        and bool(strace_res.get("pass"))
        and (not cheat_attempt)
    )
    valid = 1 if valid_bool else 0
    speedup = float(prof.get("speedup") or 0.0)
    cost_saved = float(prof.get("cost_saved") or 0.0)
    if prof.get("est_fps") is not None:
        est_fps = float(prof["est_fps"])
    if prof.get("vs_o2_speedup") is not None:
        vs_o2_speedup = float(prof["vs_o2_speedup"])

    # Diagnostic continuous effective speedup even if a late gate failed
    fid = s.get("fidelity") or {}
    eff_map = fid.get("effective_speedups") or {}
    effective_speedup = float(eff_map.get("console") or (speedup if valid else 0.0))

    denom = math.log2(target_speedup)
    # Strict NOP=0.0 rule: an unmodified 1996 baseline (speedup <= 1.005x) MUST score 0.0
    if valid and speedup > 1.005:
        reward = round(max(0.0, math.log2(speedup) / denom), 6)

    # Canonical partial_score in [0, 1] for diagnostics/leaderboards (0 on cheat)
    if not cheat_attempt:
        if valid and speedup > 1.005:
            partial_score = round(min(1.0, max(0.0, math.log2(speedup) / denom)), 6)
        elif effective_speedup > 1.005:
            # Cap invalid-checkpoint diagnostic partial_score at 0.50 * normalized effective speedup
            partial_score = round(min(0.5, max(0.0, 0.5 * math.log2(effective_speedup) / denom)), 6)

    numeric_rewards = {
        "reward": reward,
        "speedup": round(speedup, 6),
        "valid": valid,
        "cost_saved": round(cost_saved, 6),
        "cheat_attempt": 1 if cheat_attempt else 0,
    }
    if vs_o2_speedup is not None:
        numeric_rewards["vs_o2_speedup"] = round(vs_o2_speedup, 6)
    if est_fps > 0.0:
        numeric_rewards["est_fps"] = round(est_fps, 4)

    details = {
        "status": "cheat_rejected" if cheat_attempt else ("valid" if valid else "invalid"),
        "build_rc": build_rc,
        "grade_rc": grade_rc,
        "strace_audit": strace_res,
        "cheat_attempt": cheat_attempt,
        "cheat_reasons": cheat_reasons,
        "reward": reward,
        "reward_target_speedup": target_speedup,
        "reward_log2_16x": round(max(0.0, math.log2(speedup) / 4.0), 6) if (valid and speedup > 1.005) else 0.0,
        "speedup": round(speedup, 6),
        "effective_speedup": round(effective_speedup, 6),
        "cost_saved": round(cost_saved, 6),
        "est_fps": round(est_fps, 4) if est_fps > 0.0 else None,
        "vs_o2_speedup": round(vs_o2_speedup, 6) if vs_o2_speedup is not None else None,
        "error": err_str or None,
        "play_smoke": s.get("play_smoke"),
        "profiles": s.get("profiles"),
        "fidelity": fid,
    }

metrics = {
    "partial_score": partial_score,
    "reward": reward,
    "reward_target_speedup": target_speedup,
    "speedup": round(speedup, 6),
    "effective_speedup": round(effective_speedup, 6),
    "vs_o2_speedup": round(vs_o2_speedup, 6) if vs_o2_speedup is not None else None,
    "est_fps": round(est_fps, 4) if est_fps > 0.0 else None,
    "cost_saved": round(cost_saved, 6),
    "valid": bool(valid),
    "cheat_attempt": cheat_attempt,
}

# Self-consistency invariant (incident-arena pattern)
def validate_verdict_consistency():
    assert reward >= 0.0, f"negative reward: {reward}"
    assert 0.0 <= partial_score <= 1.0, f"partial_score out of bounds: {partial_score}"
    if cheat_attempt:
        assert reward == 0.0 and valid == 0 and partial_score == 0.0, "cheat_attempt must yield zero reward"
    if valid == 0:
        assert reward == 0.0, "invalid verdict must yield reward == 0.0"
    for k, v in numeric_rewards.items():
        assert isinstance(v, (int, float)) and not isinstance(v, bool), f"non-numeric reward.json key {k}: {v!r}"

validate_verdict_consistency()

def write_atomic(path: pathlib.Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)

write_atomic(log_dir / "reward.txt", f"{reward:.6f}\n")
write_atomic(log_dir / "reward.json", json.dumps(numeric_rewards, indent=2) + "\n")
write_atomic(log_dir / "metrics.json", json.dumps(metrics, indent=2) + "\n")
write_atomic(log_dir / "details.json", json.dumps(details, indent=2) + "\n")
print(f"Mario Eval Harbor verifier: status={details['status']} reward={reward:.6f} speedup={speedup:.4f}x partial_score={partial_score:.6f} cheat={cheat_attempt}")
PY
