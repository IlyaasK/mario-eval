#!/usr/bin/env python3
"""Unified multi-harness economics, timing & pathology extractor for Mario Eval v5.

Parses agent transcripts and native session logs across:
  - OpenAI Codex CLI (`sessions/codex/**/*.jsonl` + `agent-*.log`)
  - OMP (`agent-*.log`)
  - Kimi Code (`agent-*.log`)
  - OpenCode (`agent-*.log`)

Emits `usage.jsonl` (one record per invocation/session) and optionally updates
`trajectory.json["economics"]` with token counts, cache hit rate, USD cost,
speedup gain per USD / per `mev` evaluation, and harness pathology metrics.
"""
import argparse
import collections
import datetime
import glob
import json
import os
import pathlib
import re
import sys


def _parse_ts_sec(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e11 else v
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    return None


def _extract_timing_breakdown(rdir):
    """Extract true active tool-exec time vs LLM API wait vs restart/idle overhead."""
    tool_s = 0.0
    api_s = 0.0
    idle_s = 0.0
    wall_s = None

    mf = rdir / "run_manifest.json"
    if mf.is_file():
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            st, dl = float(m.get("start_epoch") or 0), float(m.get("deadline_epoch") or 0)
            paused = float(m.get("paused_seconds") or 0)
            if dl > st > 0:
                wall_s = max(0.0, (dl - st) - paused)
        except Exception:
            pass

    # 1. OMP session jsonl files (`sessions/omp*/*.jsonl`)
    omp_files = sorted(glob.glob(str(rdir / "sessions" / "omp*" / "**" / "*.jsonl"), recursive=True))
    omp_files = [f for f in omp_files if not os.path.basename(f).startswith(".")]
    for sf in omp_files:
        prev_ts = None
        prev_role = None
        with open(sf, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"message"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") != "message" or not isinstance(d.get("message"), dict):
                    continue
                msg = d["message"]
                role = msg.get("role")
                ts_end = _parse_ts_sec(d.get("timestamp"))
                ts_start = _parse_ts_sec(msg.get("timestamp"))
                if ts_end is None:
                    continue
                if role == "assistant":
                    if ts_start is not None and 0.0 < (ts_end - ts_start) <= 600.0:
                        api_s += (ts_end - ts_start)
                    elif prev_ts is not None and 0.0 < (ts_end - prev_ts) <= 600.0:
                        api_s += (ts_end - prev_ts)
                elif role == "toolResult":
                    if prev_ts is not None:
                        dt = ts_end - prev_ts
                        if 0.0 < dt <= 600.0:
                            tool_s += dt
                elif role == "user" and prev_ts is not None:
                    dt = ts_end - prev_ts
                    if 0.0 < dt <= 3600.0:
                        idle_s += dt
                prev_ts = ts_end
                prev_role = role

    # 2. Kimi wire.jsonl (`sessions/**/wire.jsonl`)
    if tool_s == 0.0 and api_s == 0.0:
        kimi_files = sorted(glob.glob(str(rdir / "sessions" / "**" / "wire.jsonl"), recursive=True))
        for kf in kimi_files:
            prev_ts = None
            with open(kf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"time"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    ts = _parse_ts_sec(d.get("time"))
                    if ts is None:
                        continue
                    if prev_ts is not None:
                        dt = ts - prev_ts
                        if 0.0 < dt <= 600.0:
                            et = str(d.get("type") or "")
                            ev = d.get("event") if isinstance(d.get("event"), dict) else {}
                            sub = str(ev.get("type") or "")
                            role = ((d.get("message") or {}).get("role") if isinstance(d.get("message"), dict) else "")
                            if sub == "tool.result" or role == "tool" or "tool" in et:
                                tool_s += dt
                            elif et == "usage.record" or role == "assistant" or sub in ("content.part", "step.end", "tool.call"):
                                api_s += dt
                            else:
                                idle_s += dt
                    prev_ts = ts

    if wall_s is not None and (tool_s > 0.0 or api_s > 0.0):
        idle_s = max(idle_s, max(0.0, wall_s - tool_s - api_s))

    if tool_s == 0.0 and api_s == 0.0:
        return {}
    return {
        "tool_exec_seconds": round(tool_s, 1),
        "api_wait_seconds": round(api_s, 1),
        "restart_overhead_seconds": round(idle_s, 1),
        "active_compute_hours": round(tool_s / 3600.0, 3),
        "api_wait_hours": round(api_s / 3600.0, 3),
        "restart_overhead_hours": round(idle_s / 3600.0, 3),
    }

PRICING_PATH = pathlib.Path(__file__).with_name("model_pricing.json")
MALFORMED_RE = re.compile(r'(?:bash|read|edit|write|grep)\s*\{\s*"(?:name|command|path)"', re.I)


def _load_pricing(run_name):
    if not PRICING_PATH.is_file():
        return None
    data = json.loads(PRICING_PATH.read_text(encoding="utf-8")).get("models", {})
    low = run_name.lower()
    for key, spec in data.items():
        if key in low:
            return spec
    return None


def extract_run(run_dir):
    rdir = pathlib.Path(run_dir)
    usage_rows = []
    tot_in = tot_cache = tot_out = tot_reason = 0
    api_calls = compactions = tool_calls = edit_calls = edit_errors = 0
    malformed_calls = repeated_loop_calls = 0
    stall_kills = 0

    run_log = rdir / "run.log"
    if run_log.is_file():
        rtext = run_log.read_text(encoding="utf-8", errors="replace")
        stall_kills = len(re.findall(r"agent stalled; restarting", rtext))

    # 1. Codex rollout sessions (exact token_count records even on turn.failed)
    codex_files = sorted(glob.glob(str(rdir / "sessions" / "codex" / "**" / "*.jsonl"), recursive=True))
    codex_tokens_found = False
    for cf in codex_files:
        last_u = None
        with open(cf, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"token_count"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                p = d.get("payload") or {}
                if d.get("type") == "event_msg" and p.get("type") == "token_count":
                    u = (p.get("info") or {}).get("total_token_usage") or {}
                    if u:
                        last_u = u
        if last_u:
            codex_tokens_found = True
            t_in = int(last_u.get("input_tokens", 0))
            t_ca = int(last_u.get("cached_input_tokens", 0))
            t_ou = int(last_u.get("output_tokens", 0))
            t_re = int(last_u.get("reasoning_output_tokens", 0))
            tot_in += t_in
            tot_cache += t_ca
            tot_out += t_ou
            tot_reason += t_re
            usage_rows.append({
                "source": "codex_session",
                "file": os.path.basename(cf),
                "input_tokens": t_in,
                "cached_input_tokens": t_ca,
                "output_tokens": t_ou,
                "reasoning_output_tokens": t_re,
            })

    # 1b. Kimi Code sessions (`sessions/{kimi,kimi-code}/**/wire.jsonl` -> token_usage or usage.record)
    kimi_files = sorted(
        glob.glob(str(rdir / "sessions" / "kimi" / "**" / "wire.jsonl"), recursive=True)
        + glob.glob(str(rdir / "sessions" / "kimi-code" / "**" / "wire.jsonl"), recursive=True)
    )
    kimi_tokens_found = False
    for kf in kimi_files:
        k_in = k_ca = k_ou = 0
        with open(kf, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "token_usage" not in line and "usage.record" not in line and "compaction" not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") in (
                    "context.compacted", "compaction.completed", "compaction.complete",
                    "full_compaction.complete", "compaction",
                ):
                    compactions += 1
                    continue
                if d.get("type") == "usage.record" and isinstance(d.get("usage"), dict):
                    tu = d["usage"]
                    kimi_tokens_found = True
                    api_calls += 1
                    i_o = int(tu.get("inputOther", tu.get("input_other", 0)) or 0)
                    i_cr = int(tu.get("inputCacheRead", tu.get("input_cache_read", 0)) or 0)
                    i_cc = int(tu.get("inputCacheCreation", tu.get("input_cache_creation", 0)) or 0)
                    o_v = int(tu.get("output", 0) or 0)
                    k_in += i_o + i_cr + i_cc
                    k_ca += i_cr
                    k_ou += o_v
                    continue
                msg = d.get("message") or d
                pl = msg.get("payload") if isinstance(msg, dict) else None
                tu = (pl.get("token_usage") if isinstance(pl, dict) else None) or (d.get("token_usage") if isinstance(d, dict) else None)
                if isinstance(tu, dict):
                    kimi_tokens_found = True
                    api_calls += 1
                    i_o = int(tu.get("input_other", 0) or 0)
                    i_cr = int(tu.get("input_cache_read", 0) or 0)
                    i_cc = int(tu.get("input_cache_creation", 0) or 0)
                    o_v = int(tu.get("output", 0) or 0)
                    k_in += i_o + i_cr + i_cc
                    k_ca += i_cr
                    k_ou += o_v
        if k_in or k_ou:
            tot_in += k_in
            tot_cache += k_ca
            tot_out += k_ou
            usage_rows.append({
                "source": "kimi_wire",
                "file": os.path.basename(kf),
                "input_tokens": k_in,
                "cached_input_tokens": k_ca,
                "output_tokens": k_ou,
                "reasoning_output_tokens": 0,
            })

    # 2. Scan agent-*.log across omp / kimi / opencode / codex
    recent_calls = collections.deque(maxlen=10)
    for alog in sorted(rdir.glob("agent-*.log")):
        inv_in = inv_ca = inv_ou = inv_re = 0
        with alog.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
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

                # Token accounting (OMP / OpenCode / Kimi / Codex turn.completed)
                if not codex_tokens_found and not kimi_tokens_found:
                    u = None
                    if t == "turn.completed" and isinstance(d.get("usage"), dict):
                        u = d["usage"]
                    elif t == "step_finish" and isinstance((d.get("part") or {}).get("tokens"), dict):
                        tok = d["part"]["tokens"]
                        c = tok.get("cache") or {}
                        inv_in += int(tok.get("input", 0)) + int(c.get("read", 0))
                        inv_ca += int(c.get("read", 0))
                        inv_ou += int(tok.get("output", 0))
                        inv_re += int(tok.get("reasoning", 0))
                        api_calls += 1
                    elif t == "message_end":
                        msg = d.get("message") or {}
                        if msg.get("role") == "assistant" and isinstance(msg.get("usage"), dict):
                            u = msg["usage"]
                    elif isinstance(d.get("usage"), dict) and t in ("final", "result", "assistant"):
                        u = d["usage"]
                    if u:
                        api_calls += 1
                        i_v = int(u.get("input", u.get("input_tokens", u.get("prompt_tokens", 0))) or 0)
                        c_v = int(u.get("cacheRead", u.get("cached_input_tokens", u.get("cache_read_input_tokens", 0))) or 0)
                        o_v = int(u.get("output", u.get("output_tokens", u.get("completion_tokens", 0))) or 0)
                        r_v = int(u.get("reasoning", u.get("reasoning_output_tokens", 0)) or 0)
                        inv_in += i_v + (c_v if "input" in u and "cacheRead" in u else 0)
                        inv_ca += c_v
                        inv_ou += o_v
                        inv_re += r_v

                if t in ("auto_compaction_end", "compaction"):
                    compactions += 1

                if t == "tool_execution_start":
                    tool_calls += 1
                    tname = str(d.get("toolName") or "")
                    if tname == "edit":
                        edit_calls += 1
                    sig = f"{tname}:{json.dumps(d.get('args') or {}, sort_keys=True)[:300]}"
                    if recent_calls.count(sig) >= 4:
                        repeated_loop_calls += 1
                    recent_calls.append(sig)
                elif t == "tool_execution_end":
                    if str(d.get("toolName") or "") == "edit" and d.get("isError"):
                        edit_errors += 1
                elif t == "item.completed":
                    item = d.get("item") or {}
                    if item.get("type") in ("command_execution", "mcp_tool_call"):
                        tool_calls += 1
                elif t == "tool_use":
                    tool_calls += 1
                elif d.get("role") == "assistant" and isinstance(d.get("tool_calls"), list):
                    for tc in d["tool_calls"]:
                        if not isinstance(tc, dict):
                            continue
                        tool_calls += 1
                        fn = tc.get("function") or {}
                        tname = str(fn.get("name") or "")
                        targs = str(fn.get("arguments") or "")
                        if tname.lower() in ("edit", "strreplacefile", "replace", "write"):
                            edit_calls += 1
                        sig = f"{tname}:{targs[:300]}"
                        if recent_calls.count(sig) >= 4:
                            repeated_loop_calls += 1
                        recent_calls.append(sig)
                elif t == "message_end":
                    msg = d.get("message") or {}
                    if msg.get("role") == "assistant":
                        content = msg.get("content") or []
                        has_tool = any(isinstance(c, dict) and c.get("type") in ("toolCall", "tool_use") for c in content)
                        text_parts = " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
                        if not has_tool and MALFORMED_RE.search(text_parts):
                            malformed_calls += 1

        if inv_in or inv_ou:
            tot_in += inv_in
            tot_cache += inv_ca
            tot_out += inv_ou
            tot_reason += inv_re
            usage_rows.append({
                "source": "agent_log",
                "file": alog.name,
                "input_tokens": inv_in,
                "cached_input_tokens": inv_ca,
                "output_tokens": inv_ou,
                "reasoning_output_tokens": inv_re,
            })

    total_tokens = tot_in + tot_out
    cache_hit = round(tot_cache / tot_in, 4) if tot_in > 0 else 0.0
    pricing = _load_pricing(rdir.name)
    usd_cost = None
    if pricing and total_tokens > 0:
        uncached_in = max(0, tot_in - tot_cache)
        usd_cost = round(
            (uncached_in * pricing["input"] + tot_cache * pricing["cache_read"] + tot_out * pricing["output"]) / 1e6,
            4,
        )

    mev_checks = 0
    mev_valid_checks = 0
    mh = rdir / "mev-history.jsonl"
    if mh.is_file():
        for ln in mh.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            mev_checks += 1
            try:
                rec = json.loads(ln)
                if rec.get("status") == "valid" and rec.get("profile_valid", True):
                    mev_valid_checks += 1
            except Exception:
                pass
    if mev_checks == 0:
        # Fallback: count explicit `mev check` shell tool invocations in agent-*.log
        for alog in sorted(rdir.glob("agent-*.log")):
            for line in alog.read_text(encoding="utf-8", errors="replace").splitlines():
                if "mev check" not in line or not line.lstrip().startswith("{"):
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("role") == "assistant" and isinstance(d.get("tool_calls"), list):
                    for tc in d["tool_calls"]:
                        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                        if str(fn.get("name") or "").lower() in ("bash", "shell", "sh") and "mev check" in str(fn.get("arguments") or ""):
                            mev_checks += 1
                elif d.get("type") == "tool_execution_start" and str(d.get("toolName") or "").lower() in ("bash", "shell"):
                    if "mev check" in json.dumps(d.get("args") or {}):
                        mev_checks += 1

    timing = _extract_timing_breakdown(rdir)
    uncached_in_out = max(0, tot_in - tot_cache) + tot_out
    econ = {
        "input_tokens": tot_in,
        "cached_input_tokens": tot_cache,
        "output_tokens": tot_out,
        "reasoning_output_tokens": tot_reason,
        "uncached_plus_output_tokens": uncached_in_out,
        "total_tokens": total_tokens,
        "cache_hit_rate": cache_hit,
        **({"usd_cost_est": usd_cost, "pricing_tier": pricing["tier"]} if usd_cost is not None else {}),
        **timing,
        "api_calls": api_calls,
        "compactions": compactions,
        "tool_calls": tool_calls,
        "mev_checks": mev_checks,
        **({"public_valid_check_rate": round(mev_valid_checks / float(mev_checks), 4)} if mev_checks > 0 and mev_valid_checks > 0 else {}),
        "harness_pathology": {
            "stall_kills": stall_kills,
            "repeated_tool_loop_calls": repeated_loop_calls,
            "malformed_tool_calls": malformed_calls,
            "edit_calls": edit_calls,
            "edit_errors": edit_errors,
            "edit_error_rate": round(edit_errors / edit_calls, 4) if edit_calls > 0 else 0.0,
        },
    }
    return econ, usage_rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run_dir", help="path to results/<run> directory")
    ap.add_argument("--update-trajectory", action="store_true", help="merge economics block into trajectory.json")
    args = ap.parse_args()

    rdir = pathlib.Path(args.run_dir)
    econ, rows = extract_run(rdir)
    if rows:
        (rdir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    tp = rdir / "trajectory.json"
    if args.update_trajectory and tp.is_file():
        traj = json.loads(tp.read_text(encoding="utf-8"))
        best = traj.get("best_valid_checkpoint") or {}
        sp = float(best.get("speedup") or 1.0)
        gain = max(0.0, sp - 1.0)
        if econ.get("usd_cost_est") and econ["usd_cost_est"] > 0:
            econ["speedup_gain_per_usd"] = round(gain / econ["usd_cost_est"], 6)
        if econ.get("mev_checks") and econ["mev_checks"] > 0:
            econ["speedup_gain_per_eval"] = round(gain / econ["mev_checks"], 6)
        traj["economics"] = econ
        tmp = tp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(traj, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, tp)

    print(json.dumps(econ, indent=2))


if __name__ == "__main__":
    main()
