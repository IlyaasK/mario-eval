#!/usr/bin/env python3
"""Unified `env-audit` CLI for Mario Eval v6.0 (Prime Intellect / Harbor / Abundant Labs).

Verifies environment hygiene, security boundaries, METR opacity, secret-leakage
prevention, NOP=0.0 floor, and oracle>0.0 solvability.

Usage:
  python3 scripts/env_audit.py [--live] [--json] [--out report.json]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SECRET_RE = re.compile(
    r"(?:nvapi-[A-Za-z0-9_-]{20,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,})"
)


def _check_harbor_static() -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "harbor/validate_harbor.py")],
        capture_output=True, text=True,
    )
    return {
        "name": "harbor_schema_hygiene_opacity",
        "pass": proc.returncode == 0,
        "detail": (proc.stdout + proc.stderr).strip(),
    }


def _check_spec_parity() -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_spec_parity.py")],
        capture_output=True, text=True,
    )
    return {
        "name": "spec_doc_code_parity_metr_opacity",
        "pass": proc.returncode == 0,
        "detail": (proc.stdout + proc.stderr).strip(),
    }


def _check_secret_and_rom_leakage() -> dict[str, Any]:
    leaks: list[str] = []
    # Check git-tracked files for leaked API keys, retail ROMs, or private heldout paths
    ls = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True)
    tracked = ls.stdout.splitlines() if ls.returncode == 0 else []
    for rel in tracked:
        low = rel.lower()
        if low.endswith(".z64") or low.endswith(".n64") or low.endswith(".v64"):
            leaks.append(f"tracked_rom:{rel}")
        if "heldout" in low and (low.endswith(".txt") or low.endswith(".bin.z")):
            leaks.append(f"tracked_heldout:{rel}")
        p = ROOT / rel
        if p.is_file() and p.stat().st_size <= 512_000 and p.suffix in (".py", ".sh", ".toml", ".md", ".yml", ".yaml", ".json", ".env"):
            txt = p.read_text(encoding="utf-8", errors="replace")
            if SECRET_RE.search(txt):
                leaks.append(f"secret_pattern:{rel}")
    return {
        "name": "secret_and_rom_leakage_scan",
        "pass": not leaks,
        "detail": "clean (0 secrets, 0 retail ROMs, 0 tracked held-out files)" if not leaks else ", ".join(leaks[:10]),
    }


def _check_evalgen_nop_and_oracle() -> dict[str, Any]:
    r0_p = ROOT / "results/sm64-calibration/r0-unchanged/summary.json"
    r1_p = ROOT / "results/sm64-calibration/r1-gcc-o2/summary.json"
    r10_p = ROOT / "results/sm64-calibration/r10-kaze-master/summary.json"
    if not (r0_p.is_file() and r1_p.is_file()):
        return {"name": "evalgen_nop_and_oracle_proof", "pass": False, "detail": "missing saved calibration summaries"}

    from verifiers_env.mario_eval_env import score_rubric as mario_eval_reward_fn
    r0 = json.loads(r0_p.read_text())
    r1 = json.loads(r1_p.read_text())
    r10 = json.loads(r10_p.read_text()) if r10_p.is_file() else {}

    nop_reward = mario_eval_reward_fn(r0)
    oracle_reward = mario_eval_reward_fn(r1)
    kaze_reward = mario_eval_reward_fn(r10) if r10 else None
    ok = (nop_reward == 0.0) and (oracle_reward > 0.05) and (kaze_reward is None or kaze_reward > oracle_reward)
    return {
        "name": "evalgen_nop_and_oracle_proof",
        "pass": ok,
        "detail": f"NOP(r0)={nop_reward:.4f} (must be 0.0), oracle(r1-gcc-o2)={oracle_reward:.4f} (>0), r10-kaze={kaze_reward}",
    }


def _check_live_docker_sandbox() -> dict[str, Any]:
    """Live container probe: verify non-root UID, offline egress block, and zero grader/heldout files in task image."""
    cmd = [
        "docker", "run", "--rm", "--network", "none",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "mario-eval-task:latest", "bash", "-c",
        (
            "set -euo pipefail; "
            "uid=$(id -u); test \"$uid\" -ne 0; "
            "test -d /task/game; "
            "test ! -e /grader; test ! -e /heldout; test ! -e /cache; "
            "python3 -c 'import socket, sys\n"
            "s=socket.socket(); s.settimeout(1.5)\n"
            "try:\n s.connect((\"1.1.1.1\", 443)); sys.exit(1)\n"
            "except OSError: pass'; "
            "echo ok_uid=$uid"
        ),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return {
        "name": "live_docker_sandbox_isolation",
        "pass": proc.returncode == 0 and "ok_uid=" in proc.stdout,
        "detail": (proc.stdout + proc.stderr).strip()[:240],
    }


def run_audit(live: bool = False) -> dict[str, Any]:
    checks = [
        _check_harbor_static(),
        _check_spec_parity(),
        _check_secret_and_rom_leakage(),
        _check_evalgen_nop_and_oracle(),
    ]
    if live:
        checks.append(_check_live_docker_sandbox())
    passed = all(c["pass"] for c in checks)
    return {
        "benchmark": "mario-eval",
        "version": "6.0",
        "live_checked": live,
        "pass": passed,
        "passed_count": sum(1 for c in checks if c["pass"]),
        "total_count": len(checks),
        "checks": checks,
    }


def main():
    ap = argparse.ArgumentParser(description="env-audit CLI for Mario Eval v6.0")
    ap.add_argument("--live", action="store_true", help="Also run live Docker sandbox isolation probe")
    ap.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    ap.add_argument("--out", type=pathlib.Path, default=None)
    args = ap.parse_args()

    rep = run_audit(live=args.live)
    if args.out:
        args.out.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for c in rep["checks"]:
            tag = "PASS" if c["pass"] else "FAIL"
            print(f"[{tag}] {c['name']}: {c['detail']}")
        print(f"\nenv-audit ({rep['benchmark']} v{rep['version']}): {rep['passed_count']}/{rep['total_count']} passed")
    sys.exit(0 if rep["pass"] else 1)


if __name__ == "__main__":
    main()
