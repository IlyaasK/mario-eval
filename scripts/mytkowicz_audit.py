#!/usr/bin/env python3
"""Mytkowicz (ASPLOS 2009) Direct-Mapped I-Cache Layout Perturbation Auditor (Mario Eval v6.0).

On MIPS VR4300's 16 KB direct-mapped I-cache (associativity = 1, 32 B lines),
incidental address alignment shifts can swing CPU cycles by +-5-15%.
This auditor injects benign `.text` alignment pads (0, +32B, +64B, +1024B) into
a temporary copy of a submission, grades each perturbation on public or held-out
routes, and reports the exact layout-induced variance band (mean, SD, IQR, spread)
to separate genuine microarchitectural optimization from brittle NOP-padding luck.
"""
import argparse
import json
import math
import pathlib
import shutil
import subprocess
import sys
import tempfile

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_perturbation(src_dir: pathlib.Path, pad_bytes: int, heldout: str | None, out_dir: pathlib.Path) -> dict:
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"mev-mytk-{pad_bytes}-"))
    try:
        cand = work / "src"
        shutil.copytree(
            src_dir, cand,
            ignore=shutil.ignore_patterns(".git", "build", "build_play", "build_*", "*.z64", "*.elf"),
        )
        if pad_bytes > 0:
            # Append a benign, unused aligned NOP sled at the end of math_util.c to
            # shift subsequent .text symbols modulo 16 KB without changing semantics.
            target = cand / "src" / "engine" / "math_util.c"
            if target.is_file():
                nops = max(1, pad_bytes // 4)
                gadget = (
                    f"\n/* mario-eval mytkowicz layout probe (+{pad_bytes}B) */\n"
                    f"__attribute__((used)) static void mev_mytkowicz_pad_{pad_bytes}(void) {{\n"
                    f"    __asm__ volatile(\".rept {nops}\\nnop\\n.endr\");\n"
                    f"}}\n"
                )
                target.write_text(target.read_text(encoding="utf-8", errors="replace") + gadget, encoding="utf-8")

        g_out = out_dir / f"pad_{pad_bytes}"
        g_out.mkdir(parents=True, exist_ok=True)
        cmd = [str(ROOT / "scripts" / "grade.sh"), str(cand), str(g_out)]
        if heldout:
            cmd += ["--heldout", str(heldout)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        sp_path = g_out / "summary.json"
        if not sp_path.is_file():
            return {"pad_bytes": pad_bytes, "status": "error", "rc": r.returncode}
        s = json.loads(sp_path.read_text(encoding="utf-8"))
        prof = (s.get("profiles") or {}).get("console") or {}
        spd = (s.get("profiles") or {}).get("speed") or {}
        return {
            "pad_bytes": pad_bytes,
            "status": s.get("status"),
            "console_speedup": prof.get("speedup"),
            "cpu_speedup": spd.get("speedup"),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def summarize_perturbations(rows: list[dict]) -> dict:
    valid_con = [float(r["console_speedup"]) for r in rows if r.get("status") == "valid" and r.get("console_speedup")]
    valid_cpu = [float(r["cpu_speedup"]) for r in rows if r.get("status") == "valid" and r.get("cpu_speedup")]
    out = {"perturbations": rows, "n_valid": len(valid_con), "n_total": len(rows)}
    if len(valid_con) >= 2:
        out["console_mean"] = round(float(np.mean(valid_con)), 4)
        out["console_sd"] = round(float(np.std(valid_con, ddof=1)), 4)
        out["console_spread"] = round(float(max(valid_con) - min(valid_con)), 4)
        out["layout_sensitive"] = bool(out["console_spread"] >= 0.03)
    if len(valid_cpu) >= 2:
        out["cpu_mean"] = round(float(np.mean(valid_cpu)), 4)
        out["cpu_sd"] = round(float(np.std(valid_cpu, ddof=1)), 4)
        out["cpu_spread"] = round(float(max(valid_cpu) - min(valid_cpu)), 4)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("src_dir", help="path to SM64 candidate source directory")
    ap.add_argument("--pads", default="0,32,64,1024", help="comma-separated .text byte shifts")
    ap.add_argument("--heldout", default=None, help="optional held-out replay directory")
    ap.add_argument("--out", default=None, help="optional output directory for summaries")
    args = ap.parse_args()
    pads = [int(x.strip()) for x in args.pads.split(",") if x.strip()]
    out_dir = pathlib.Path(args.out) if args.out else pathlib.Path(tempfile.mkdtemp(prefix="mev-mytk-out-"))
    rows = [run_perturbation(pathlib.Path(args.src_dir), p, args.heldout, out_dir) for p in pads]
    rep = summarize_perturbations(rows)
    (out_dir / "mytkowicz_report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()
