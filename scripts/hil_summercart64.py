#!/usr/bin/env python3
"""Real 1996 4 MB Nintendo 64 Hardware-in-the-Loop (HIL) Verification Client (Mario Eval v6.0).

Integrates physical 4 MB N64 silicon via SummerCart64 (`sc64deployer server :9064`,
~23.8 MiB/s USB-C ROM upload) and IS-Viewer 64 / UNFLoader debug telemetry:
  1. Uploads a candidate `.z64` ROM directly to the attached physical N64 (`--direct`).
  2. Streams frame telemetry (`@mev_hil {frame, count_ticks, dpc_clock, dpc_pipe_busy,
     dpc_tmem_busy, dpc_buf_busy, vi_fields}`) from real 46.875 MHz `osGetCount()` and
     62.5 MHz hardware RDP `DPC_*` counters.
  3. Regresses `ares`-instrumented `est_console_ms` against physical 1996 silicon frame
     time across Kaze rungs & top agent submissions, emitting Pearson `r`, `R^2`,
     Spearman `rho`, and mean absolute percentage error (`MAPE`) for the
     "Verified on 1996 Silicon" gold certification badge.
"""
import argparse
import json
import math
import pathlib
import re
import subprocess
import sys

import numpy as np


def parse_hil_stream(text: str) -> list[dict]:
    """Parse `@mev_hil {...}` JSONL telemetry lines emitted over IS-Viewer/UNFLoader."""
    rows = []
    for ln in text.splitlines():
        m = re.search(r"@mev_hil\s+(\{.*\})", ln)
        if not m:
            continue
        try:
            d = json.loads(m.group(1))
        except Exception:
            continue
        if isinstance(d, dict) and "count_ticks" in d:
            # VR4300 COP0 Count ticks at 46.875 MHz (46,875 ticks/ms); RDP DPC_* at 62.5 MHz
            d["hw_cpu_ms"] = round(float(d["count_ticks"]) / 46875.0, 4)
            if "dpc_pipe_busy" in d:
                d["hw_rdp_ms"] = round(float(d["dpc_pipe_busy"]) / 62500.0, 4)
            if "vi_fields" in d:
                d["hw_vi_ms"] = round(float(d["vi_fields"]) * (1000.0 / 59.94), 4)
            rows.append(d)
    return rows


def correlate_emu_vs_silicon(pairs: list[tuple[float, float]]) -> dict:
    """Compute Pearson r, R^2, Spearman rho, and MAPE between (emu_ms, hw_ms) pairs."""
    if len(pairs) < 2:
        return {"n": len(pairs), "error": "need >= 2 calibration points"}
    emu = np.array([p[0] for p in pairs], dtype=np.float64)
    hw = np.array([p[1] for p in pairs], dtype=np.float64)
    r = float(np.corrcoef(emu, hw)[0, 1]) if np.std(emu) > 0 and np.std(hw) > 0 else 0.0
    # Pure-NumPy Spearman rank correlation (zero scipy dependency)
    rx = np.argsort(np.argsort(emu)).astype(np.float64)
    ry = np.argsort(np.argsort(hw)).astype(np.float64)
    rho = float(np.corrcoef(rx, ry)[0, 1]) if np.std(rx) > 0 and np.std(ry) > 0 else 0.0
    mape = float(np.mean(np.abs(emu - hw) / np.maximum(hw, 1e-9)) * 100.0)
    return {
        "n_points": len(pairs),
        "pearson_r": round(r, 5),
        "r_squared": round(r * r, 5),
        "spearman_rho": round(rho, 5),
        "mape_pct": round(mape, 2),
        "verified_1996_silicon": bool(r * r >= 0.90 and rho >= 0.95),
    }


def upload_and_capture(rom_path: pathlib.Path, remote: str | None, timeout_s: int) -> dict:
    """Upload ROM via `sc64deployer` (local USB-C or TCP `host:9064`) and capture debug stream."""
    base = ["sc64deployer"]
    if remote:
        base += ["--remote", remote]
    up = subprocess.run([*base, "upload", "--direct", str(rom_path)], capture_output=True, text=True, timeout=60)
    if up.returncode != 0:
        return {"status": "upload_failed", "stderr": up.stderr[:500]}
    dbg = subprocess.run([*base, "debug"], capture_output=True, text=True, timeout=timeout_s)
    rows = parse_hil_stream(dbg.stdout + "\n" + dbg.stderr)
    return {
        "status": "completed" if rows else "no_telemetry",
        "frames_captured": len(rows),
        "mean_hw_cpu_ms": round(float(np.mean([r["hw_cpu_ms"] for r in rows])), 3) if rows else None,
        "mean_hw_rdp_ms": round(float(np.mean([r["hw_rdp_ms"] for r in rows if "hw_rdp_ms" in r])), 3) if any("hw_rdp_ms" in r for r in rows) else None,
        "rows": rows,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="upload ROM to SummerCart64 and capture real-N64 telemetry")
    p_run.add_argument("rom", help="path to .z64 ROM")
    p_run.add_argument("--remote", default=None, help="sc64deployer server address (e.g. 127.0.0.1:9064)")
    p_run.add_argument("--timeout", type=int, default=45)
    p_cor = sub.add_parser("calibrate", help="correlate ares est_console_ms vs real N64 JSON pairs")
    p_cor.add_argument("pairs_json", help="JSON file with [[emu_ms, hw_ms], ...]")
    args = ap.parse_args()
    if args.cmd == "run":
        print(json.dumps(upload_and_capture(pathlib.Path(args.rom), args.remote, args.timeout), indent=2))
    else:
        pairs = json.loads(pathlib.Path(args.pairs_json).read_text(encoding="utf-8"))
        print(json.dumps(correlate_emu_vs_silicon([(float(a), float(b)) for a, b in pairs]), indent=2))


if __name__ == "__main__":
    main()
