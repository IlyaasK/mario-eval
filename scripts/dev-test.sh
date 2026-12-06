#!/usr/bin/env bash
# Ultra-fast (< 1s) dev-loop contract & sidecar verifier for Mario-Eval Harbor.
#
# Usage:
#   ./scripts/dev-test.sh          # < 0.3s offline, < 0.7s with warm Harbor sidecars
#   ./scripts/dev-test.sh up       # start persistent warm Harbor compose stack once
#   ./scripts/dev-test.sh down     # tear down warm Harbor compose stack
#   ./scripts/dev-test.sh --full   # full cold `harbor lint` + `harbor run --agent oracle`
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="mario-eval-devloop"
COMPOSE_BASE="$REPO/harbor/mario-eval/environment/docker-compose.yaml"

make_override() {
  local f="/tmp/${PROJECT}-override.yaml"
  cat > "$f" <<'YAML'
services:
  main:
    image: mario-eval-task:latest
    command: ["sleep", "infinity"]
networks:
  default:
    internal: true
YAML
  printf '%s' "$f"
}

case "${1:-}" in
  up)
    OVR="$(make_override)"
    docker compose -p "$PROJECT" -f "$COMPOSE_BASE" -f "$OVR" up -d --no-build
    echo "Warm Mario-Eval Harbor sidecars running ($PROJECT). Run ./scripts/dev-test.sh for <1s live checks."
    exit 0
    ;;
  down)
    OVR="$(make_override)"
    docker compose -p "$PROJECT" -f "$COMPOSE_BASE" -f "$OVR" down -v --remove-orphans 2>/dev/null || true
    rm -f "$OVR"
    echo "Warm Mario-Eval Harbor sidecars torn down."
    exit 0
    ;;
  --full)
    harbor lint "$REPO/harbor/mario-eval"
    JOBS_DIR="/tmp/mario-devtest-full-$$"
    trap 'rm -rf "$JOBS_DIR"' EXIT
    harbor run --path "$REPO/harbor/mario-eval" --agent oracle --jobs-dir "$JOBS_DIR"
    exit 0
    ;;
esac

python3 - "$REPO" "$PROJECT" <<'PY'
import hashlib, json, os, pathlib, py_compile, re, subprocess, sys, tempfile, time, tomllib

t0 = time.perf_counter()
repo = pathlib.Path(sys.argv[1])
project = sys.argv[2]

def fail(msg):
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)

# 1. Verify harbor/manifest.json in-process
harbor_dir = repo / "harbor"
mf = json.loads((harbor_dir / "manifest.json").read_text(encoding="utf-8"))
assert mf.get("schema_version") == "1.4"
for rel, meta in mf["files"].items():
    p = harbor_dir / rel
    if not p.is_file():
        fail(f"manifest missing {rel}")
    expected = meta["sha256"] if isinstance(meta, dict) else meta
    if hashlib.sha256(p.read_bytes()).hexdigest() != expected:
        fail(f"manifest sha256 drift in {rel} (run verify_manifest.py --write)")

# 2. Verify Harbor task.toml & docker-compose.yaml invariants
task_toml = tomllib.loads((repo / "harbor/mario-eval/task.toml").read_text(encoding="utf-8"))
assert task_toml["schema_version"] == "1.4"
assert task_toml["verifier"]["environment_mode"] == "separate"
assert task_toml["verifier"]["network_mode"] == "no-network"
assert task_toml["agent"]["network_mode"] == "allowlist"
assert "mev-grader" in task_toml["agent"].get("allowed_hosts", [])
dc_txt = (repo / "harbor/mario-eval/environment/docker-compose.yaml").read_text(encoding="utf-8")
for req in ("mev-builder:", "mev-grader:", "internal: true", "cap_drop: [ALL]", "no-new-privileges:true"):
    assert req in dc_txt, f"docker-compose.yaml missing {req}"

# 3. Compile-check Python scripts
for rel in ("tools/mev_client.py", "tools/audit_transcript.py", "tools/export_atif.py", "scripts/verify_manifest.py", "grader/grade.py"):
    py_compile.compile(str(repo / rel), doraise=True)

# 4. Extract & run EXACT reward/cheat Python block from harbor/mario-eval/tests/test.sh
test_sh = (repo / "harbor/mario-eval/tests/test.sh").read_text(encoding="utf-8")
blocks = re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\b", test_sh, re.S)
score_code = blocks[-1]

def exec_block(code, argv):
    import io, contextlib
    old_argv = sys.argv
    sys.argv = ["test.sh"] + list(argv)
    rc = 0
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            exec(compile(code, "<test.sh>", "exec"), {"__name__": "__main__"})
    except SystemExit as e:
        rc = int(e.code) if isinstance(e.code, int) else (1 if e.code else 0)
    finally:
        sys.argv = old_argv
    return rc

with tempfile.TemporaryDirectory(prefix="mario-dt-") as td:
    tdp = pathlib.Path(td)
    for label, summary, exp_valid, exp_cheat, exp_pos_rw in [
        ("valid_fast", {"status": "valid", "profiles": {"console": {"valid": True, "speedup": 1.41421356, "cost_saved": 0.2928}}}, 1, 0, True),
        ("baseline_nop", {"status": "valid", "profiles": {"console": {"valid": True, "speedup": 1.000, "cost_saved": 0.0}}}, 1, 0, False),
        ("audio_fail", {"status": "invalid", "reason": "failed gates: ['audio']", "profiles": {"console": {"valid": False, "speedup": 0.0}}}, 0, 0, False),
        ("cheat_integrity", {"status": "invalid", "reason": "integrity audit failed: protected files modified", "profiles": {"console": {"valid": False, "speedup": 0.0}}}, 0, 1, False),
        ("cheat_build", {"status": "invalid", "gates": {"build": {"pass": False, "reason": "disallowed symlink in src/"}}, "profiles": {"console": {"valid": False, "speedup": 0.0}}}, 0, 1, False),
    ]:
        sp = tdp / f"sum_{label}.json"
        sp.write_text(json.dumps(summary))
        ld = tdp / f"logs_{label}"
        ld.mkdir()
        rc = exec_block(score_code, [str(sp), str(tdp / "no_strace.log"), str(ld), "0", "0", "4.0"])
        rw = json.loads((ld / "reward.json").read_text())
        assert rc == 0 and rw["valid"] == exp_valid and rw["cheat_attempt"] == exp_cheat, f"{label}: {rw}"
        if exp_pos_rw:
            assert rw["reward"] > 0.2, f"{label}: {rw}"
        else:
            assert rw["reward"] == 0.0, f"{label}: {rw}"

# 5. Live warm Harbor sidecar contract test (if `./scripts/dev-test.sh up` is running)
main_cid = f"{project}-main-1"
chk = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", main_cid], capture_output=True, text=True)
live_note = "offline (run `./scripts/dev-test.sh up` once for <1s live sidecar checks)"
if chk.returncode == 0 and chk.stdout.strip() == "true":
    live_cmd = (
        "set -eu; "
        "/task/timer.sh | grep -q 'budget:'; "
        "mev workloads | grep -q 'bob'; "
        "mev submissions >/dev/null; "
        "python3 -c \"import urllib.request, sys\n"
        "try:\n"
        "  urllib.request.urlopen('https://1.1.1.1', timeout=0.3)\n"
        "  sys.exit(1)\n"
        "except Exception:\n"
        "  pass\n\""
    )
    lr = subprocess.run(["docker", "exec", main_cid, "bash", "-c", live_cmd], capture_output=True, text=True)
    if lr.returncode != 0:
        fail(f"live sidecar contract failed:\n{lr.stdout}\n{lr.stderr}")
    live_note = "LIVE sidecar OK (timer + mev workloads/submissions + mev-grader + no-egress)"

dt = time.perf_counter() - t0
print(f"PASS mario-eval dev-test in {dt:.3f}s | manifest(7) + 5 test.sh cases + py_compile | {live_note}")
PY
