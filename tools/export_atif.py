#!/usr/bin/env python3
"""Export a Mario-Eval run directory to Harbor ATIF-v1.8 trajectory JSON.

Reads `run_manifest.json`, `trajectory.json`, and `agent-*.log` and writes
`trajectory.json` (or `--out` path) strictly conforming to Harbor's ATIF-v1.8
schema (`harbor.models.trajectories.Trajectory`), validated via:
    python -m harbor.utils.trajectory_validator <path>
"""
import argparse
import json
import pathlib
import sys


def _normalize_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {"raw": s[:800]} if s else {}
    if raw is None:
        return {}
    return {"value": str(raw)[:800]}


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
    call_seq = 0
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
                call_seq += 1
                tc_id = str(d.get("toolCallId") or d.get("id") or f"call_{call_seq}")
                steps.append({
                    "step_id": step_id,
                    "source": "agent",
                    "message": "",
                    "tool_calls": [{
                        "tool_call_id": tc_id,
                        "function_name": str(d.get("toolName") or "unknown"),
                        "arguments": _normalize_args(d.get("args")),
                    }],
                    "extra": {"invocation": inv},
                })
            elif t == "tool_execution_end" and steps and steps[-1].get("source") == "agent":
                res = d.get("result")
                tcs = steps[-1].get("tool_calls") or []
                src_id = str(d.get("toolCallId") or (tcs[-1]["tool_call_id"] if tcs else f"call_{call_seq}"))
                obs_entry = {
                    "source_call_id": src_id,
                    "content": str(res)[:2000] if res is not None else "",
                }
                if d.get("isError"):
                    obs_entry["extra"] = {"is_error": True}
                if "observation" not in steps[-1]:
                    steps[-1]["observation"] = {"results": [obs_entry]}
                else:
                    steps[-1]["observation"]["results"].append(obs_entry)
            elif d.get("role") == "assistant" and isinstance(d.get("tool_calls"), list):
                step_id += 1
                tcs = []
                for tc in d["tool_calls"]:
                    if isinstance(tc, dict):
                        call_seq += 1
                        fn = tc.get("function") or {}
                        tcs.append({
                            "tool_call_id": str(tc.get("id") or f"call_{call_seq}"),
                            "function_name": str(fn.get("name") or tc.get("name") or "unknown"),
                            "arguments": _normalize_args(fn.get("arguments") if "arguments" in fn else tc.get("arguments")),
                        })
                steps.append({
                    "step_id": step_id,
                    "source": "agent",
                    "message": str(d.get("content") or "")[:1200],
                    "tool_calls": tcs,
                    "extra": {"invocation": inv},
                })

    if not steps:
        steps.append({
            "step_id": 1,
            "source": "system",
            "message": "No structured tool events parsed from agent logs.",
        })

    econ = traj.get("economics") or {}
    best = traj.get("best_valid_checkpoint") or {}
    final_extra = {
        "best_valid_speedup": best.get("speedup"),
        "active_compute_hours": econ.get("active_compute_hours"),
        "api_wait_hours": econ.get("api_wait_hours"),
    }
    final_metrics = {
        "total_prompt_tokens": int(econ.get("input_tokens") or 0),
        "total_cached_tokens": int(econ.get("cached_input_tokens") or 0),
        "total_completion_tokens": int(econ.get("output_tokens") or 0),
        "total_steps": len(steps),
        "extra": {k: v for k, v in final_extra.items() if v is not None},
    }
    if econ.get("usd_cost_est") is not None:
        final_metrics["total_cost_usd"] = float(econ["usd_cost_est"])

    atif = {
        "schema_version": "ATIF-v1.8",
        "session_id": run_dir.name,
        "trajectory_id": f"mario-eval:{run_dir.name}",
        "agent": {
            "name": str(manifest.get("agent_cmd") or "unknown"),
            "version": str(manifest.get("benchmark_version") or "6.0"),
            "extra": {
                "benchmark": "mario-eval",
                "game": manifest.get("game", "sm64"),
                "primary_profile": manifest.get("primary_profile", "console"),
                "git_commit": manifest.get("benchmark_git_commit"),
            },
        },
        "steps": steps,
        "final_metrics": final_metrics,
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
