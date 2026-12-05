#!/usr/bin/env bash
# Harbor verifier for Mario Eval v6.0.
# Mounted ONLY at verification time (never visible to the agent).
# Sanitizes environment (PATH/LD_PRELOAD/PYTHONPATH), optionally audits build syscalls
# with strace, grades /task/game via the clean-room grader, and writes:
#   - /logs/verifier/reward.txt  (scalar RLVR reward in [0, 1+]; 0.0 on NOP or any gate fail)
#   - /logs/verifier/reward.json (multi-metric breakdown: speedup, ETS harmonic, y_Kaze, gates)
set -euo pipefail

unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH PYTHONSTARTUP BASH_ENV ENV
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

LOG_DIR="${MEV_VERIFIER_LOG_DIR:-/logs/verifier}"
mkdir -p "$LOG_DIR"

GAME_DIR="${MEV_GAME_DIR:-/task/game}"
CORPUS_DIR="${MEV_CORPUS_DIR:-/opt/mario-eval/sm64/corpus}"
CACHE_DIR="${MEV_REFERENCE_DIR:-/opt/mario-eval/cache/sm64}"
OUT_DIR="$(mktemp -d /tmp/harbor-mev-grade.XXXXXX)"
trap 'rm -rf "$OUT_DIR"' EXIT

EXTRA_ARGS=()
if [ -n "${MEV_HELDOUT_DIR:-}" ] && [ -d "${MEV_HELDOUT_DIR:-}" ]; then
  EXTRA_ARGS+=(--heldout "$MEV_HELDOUT_DIR")
fi

# Run clean-room grader: prefer local clean-room mount (/opt/mario-eval), else HTTP sidecar (MEV_GRADER_URL)
STRACE_LOG="$OUT_DIR/strace.log"
set +e
if [ -d "$CORPUS_DIR" ] && [ -d "$CACHE_DIR" ] && [ -f "/opt/mario-eval/grader/grade.py" ]; then
  GRADE_CMD=(python3 -m grader.grade grade "$GAME_DIR" --corpus "$CORPUS_DIR" --cache "$CACHE_DIR" --out "$OUT_DIR" --play-smoke "${EXTRA_ARGS[@]}")
  if command -v strace >/dev/null 2>&1 && [ "${MEV_STRACE_AUDIT:-1}" = "1" ]; then
    strace -f -e trace=execve,connect -o "$STRACE_LOG" "${GRADE_CMD[@]}" >"$LOG_DIR/grader.log" 2>&1
    GRADE_RC=$?
  else
    "${GRADE_CMD[@]}" >"$LOG_DIR/grader.log" 2>&1
    GRADE_RC=$?
  fi
elif [ -n "${MEV_GRADER_URL:-}" ] && command -v mev >/dev/null 2>&1; then
  rm -f /tmp/mev-last-check/summary.json
  mev check --json >"$OUT_DIR/stdout.json" 2>"$LOG_DIR/grader.log"
  GRADE_RC=$?
  if [ -f /tmp/mev-last-check/summary.json ]; then
    cp /tmp/mev-last-check/summary.json "$OUT_DIR/summary.json"
  elif [ -s "$OUT_DIR/stdout.json" ]; then
    cp "$OUT_DIR/stdout.json" "$OUT_DIR/summary.json"
  fi
else
  echo "error: neither /opt/mario-eval clean-room grader nor MEV_GRADER_URL sidecar is available" >"$LOG_DIR/grader.log"
  GRADE_RC=2
fi
set -e

python3 - "$OUT_DIR/summary.json" "$STRACE_LOG" "$LOG_DIR" "$GRADE_RC" <<'PY'
import json, math, pathlib, sys
sys.path.insert(0, "/opt/mario-eval")
try:
    from grader.grade import audit_strace_log
except Exception:
    def audit_strace_log(_p):
        return {"pass": True, "violations": []}

summary_p = pathlib.Path(sys.argv[1])
strace_p = pathlib.Path(sys.argv[2])
log_dir = pathlib.Path(sys.argv[3])
grade_rc = int(sys.argv[4])

strace_res = audit_strace_log(strace_p) if strace_p.is_file() else {"pass": True, "violations": []}

reward = 0.0
numeric_rewards = {
    "reward": 0.0,
    "speedup": 0.0,
    "valid": 0,
    "cost_saved": 0.0,
}
details = {
    "status": "invalid",
    "grade_rc": grade_rc,
    "strace_audit": strace_res,
    "reward": 0.0,
    "speedup": 0.0,
}

if summary_p.is_file():
    s = json.loads(summary_p.read_text(encoding="utf-8"))
    prof = (s.get("profiles") or {}).get("console") or {}
    valid = (s.get("status") == "valid") and bool(prof.get("valid")) and bool(strace_res.get("pass"))
    sp = float(prof.get("speedup") or 0.0)
    cs = float(prof.get("cost_saved") or 0.0)
    # Strict NOP=0.0 rule: an unmodified 1996 baseline (speedup <= 1.005x) MUST score 0.0
    if valid and sp > 1.005:
        reward = round(max(0.0, math.log2(sp) / 4.0), 6)
    numeric_rewards = {
        "reward": reward,
        "speedup": round(sp, 6),
        "valid": 1 if valid else 0,
        "cost_saved": round(cs, 6),
    }
    if prof.get("vs_o2_speedup") is not None:
        numeric_rewards["vs_o2_speedup"] = round(float(prof["vs_o2_speedup"]), 6)
    details.update({
        "status": "valid" if valid else "invalid",
        "speedup": round(sp, 4),
        "vs_o2_speedup": prof.get("vs_o2_speedup"),
        "cost_saved": prof.get("cost_saved"),
        "reward": reward,
        "reason": s.get("reason") or (None if strace_res["pass"] else "strace_audit_failed"),
    })
    (log_dir / "summary.json").write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")

(log_dir / "reward.txt").write_text(f"{reward:.6f}\n", encoding="utf-8")
(log_dir / "reward.json").write_text(json.dumps(numeric_rewards, indent=2) + "\n", encoding="utf-8")
(log_dir / "details.json").write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")
print(json.dumps(details, indent=2))
PY
