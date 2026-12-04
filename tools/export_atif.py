#!/usr/bin/env python3
"""Export a Mario-Eval run directory to Harbor / Prime Intellect ATIF v1.8 trajectory JSON.

Reads `run_manifest.json`, `trajectory.json`, `agent-*.log`, and `mev-history.jsonl`
and writes `atif_trajectory.json` conforming to ATIF v1.8 (`schema_version: "v1.8"`),
making every Mario-Eval run directly consumable by Harbor, SWE-Marathon analyzers,
and Prime Intellect `verifiers v1` trace pipelines.
"""
import argparse
import json
import pathlib
import sys


def export_atif(run_dir: pathlib.Path, out_path: pathlib.Path | None = None) -> dict:
    manifest = {}
    mf = run_dir / "run_manifest.json"
    if mf.is_file():
        manifest = json.loads(mf.read_text(encoding="utf-8"))

    traj = {}
    tf = run_dir / "trajectory.json"
    if tf.is_file():
        traj = json.loads(tf.read_text(encoding="utf-8"))

    steps = []
    step_id = 0
    for alog in sorted(run_dir.glob("agent-*.log")):
        inv = alog.stem
        for line in alog.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                d = json.loads(s)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("type") or d.get("event") or ""
            if t == "tool_execution_start":
                step_id += 1
                steps.append({
                    "step_id": step_id,
                    "source": "agent",
                    "invocation": inv,
                    "tool_calls": [{
                        "name": str(d.get("toolName") or ""),
                        "arguments": d.get("args") or {},
                    }],
                })
            elif t == "tool_execution_end" and steps and steps[-1].get("source") == "agent":
                res = d.get("result")
                steps[-1]["observation"] = {
                    "is_error": bool(d.get("isError", False)),
                    "summary": str(res)[:800] if res is not None else "",
                }
            elif d.get("role") == "assistant" and isinstance(d.get("tool_calls"), list):
                step_id += 1
                tcs = []
                for tc in d["tool_calls"]:
                    if isinstance(tc, dict):
                        fn = tc.get("function") or {}
                        tcs.append({"name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or "")[:800]})
                steps.append({
                    "step_id": step_id,
                    "source": "agent",
                    "invocation": inv,
                    "message": str(d.get("content") or "")[:1200],
                    "tool_calls": tcs,
                })

    econ = traj.get("economics") or {}
    best = traj.get("best_valid_checkpoint") or {}
    atif = {
        "schema_version": "v1.8",
        "session_id": run_dir.name,
        "trajectory_id": f"mario-eval:{run_dir.name}",
        "agent": {
            "name": manifest.get("agent_cmd", "unknown"),
            "version": manifest.get("benchmark_version", "6.0"),
            "extra": {
                "benchmark": "mario-eval",
                "game": manifest.get("game", "sm64"),
                "primary_profile": manifest.get("primary_profile", "console"),
                "git_commit": manifest.get("benchmark_git_commit"),
            },
        },
        "steps": steps,
        "final_metrics": {
            "total_prompt_tokens": int(econ.get("input_tokens") or 0),
            "total_cached_tokens": int(econ.get("cached_input_tokens") or 0),
            "total_completion_tokens": int(econ.get("output_tokens") or 0),
            "total_cost_usd": econ.get("usd_cost_est"),
            "total_steps": len(steps),
            "best_valid_speedup": best.get("speedup"),
            "active_compute_hours": econ.get("active_compute_hours"),
            "api_wait_hours": econ.get("api_wait_hours"),
        },
        "extra": {
            "run_analytics": traj.get("run_analytics") or {},
            "host_checkpoints": traj.get("host_checkpoints") or [],
        },
    }
    if out_path is not None:
        out_path.write_text(json.dumps(atif, indent=2) + "\n", encoding="utf-8")
    return atif


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run_dir", help="path to results/<run>")
    ap.add_argument("--out", help="output JSON path (default: <run_dir>/atif_trajectory.json)")
    args = ap.parse_args()
    rdir = pathlib.Path(args.run_dir)
    out = pathlib.Path(args.out) if args.out else (rdir / "atif_trajectory.json")
    atif = export_atif(rdir, out)
    print(f"wrote {out} ({len(atif['steps'])} steps, schema={atif['schema_version']})")


if __name__ == "__main__":
    main()
