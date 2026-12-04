#!/usr/bin/env python3
"""Statistical rigor, hardware roofline (%SoL), fast_p, MarginStress & Kaze overlap for Mario Eval v5.

Implements:
  - Paired hierarchical bootstrap (B=10,000) across routes and seeds -> 95% CIs
    (supports both K>=3 multi-seed free/NIM runs and K=1 paid frontier runs).
  - Pairwise paired-bootstrap p-values + Benjamini-Hochberg FDR (q=0.05)
    significance cliques (rank bands without spurious tie-breaking).
  - pass@k & pass^k milestone reliability across multi-seed runs.
  - KernelBench-style fast_p curve and physical N64 hardware roofline (%SoL).
  - MarginStress gate-cliff proximity detector.
  - Public-course-only edit ratio & Kaze r10-kaze-master 8-gram diff overlap.
"""
import argparse
import json
import math
import pathlib
import re
import subprocess
import sys

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC_COURSES = {"bob", "wf", "jrb", "ddd", "bitfs", "rr"}
PUBLIC_LEVEL_DIRS = {"levels/bob/", "levels/wf/", "levels/jrb/", "levels/ddd/", "levels/bitfs/", "levels/rr/"}
KAZE_PATCH = ROOT / "sm64" / "calibration" / "r10-kaze-master.patch"

# Physical 4 MB N64 hardware speed-of-light lower bounds per 30 Hz logical frame:
#   - 60 Hz VI scanout (2 * 320*240*2 = 307.2 KB) @ 250 MB/s sustained = 1.2288 ms
#   - Minimum 1-cycle Z-clear + color clear (320*240*2*2 / 4 px/gclk @ 62.5 MHz) ~ 1.2288 ms
N64_MEM_FLOOR_MS = 1.2288
N64_RDP_CLEAR_FLOOR_MS = 1.2288


def _route_section_weight(wid):
    if wid in PUBLIC_COURSES:
        return "public"
    if wid.startswith("heldout-mash-"):
        return "heldout_mash"
    return "heldout_scripted"


def extract_route_speedups(summary, profile="console"):
    """Return {wid: speedup} for held-out routes (or public if no held-out)."""
    metric = {
        "console": "est_console_ms",
        "stutter": "est_console_p99_ms",
        "speed": "cpu_effective_cycles",
        "rdp": "rdp_busy",
        "rsp": "rsp_busy",
        "traffic": "rdram_bytes",
        "memory": "footprint_bytes",
    }.get(profile, "est_console_ms")
    wls = summary.get("workloads") or {}
    out = {}
    has_heldout = any(wid not in PUBLIC_COURSES for wid in wls)
    for wid, w in wls.items():
        if has_heldout and wid in PUBLIC_COURSES:
            continue
        r = (w.get("ratios") or {}).get(metric)
        if r and float(r) > 0:
            out[wid] = 1.0 / float(r)
    return out


def weighted_geomean_from_routes(route_map):
    scripted = [v for k, v in route_map.items() if _route_section_weight(k) == "heldout_scripted"]
    mash = [v for k, v in route_map.items() if _route_section_weight(k) == "heldout_mash"]
    if scripted and mash:
        gs = float(np.exp(np.mean(np.log(np.maximum(scripted, 1e-12)))))
        gm = float(np.exp(np.mean(np.log(np.maximum(mash, 1e-12)))))
        return float(math.exp(0.75 * math.log(gs) + 0.25 * math.log(gm)))
    vals = list(route_map.values())
    if not vals:
        return 1.0
    return float(np.exp(np.mean(np.log(np.maximum(vals, 1e-12)))))


def weighted_ets_harmonic_from_routes(route_map):
    """Equal-Time Harmonic Mean Speedup (Eeckhout IEEE CAL 2024 / AlgoTune / GSO):
    ETS = 1 / sum(w_r * (T_cand / T_base)) = 1 / sum(w_r / S_r).
    Physically exact reciprocal of weighted normalized frame time (`cost_saved = 1 - 1/ETS`)."""
    scripted = [1.0 / max(v, 1e-12) for k, v in route_map.items() if _route_section_weight(k) == "heldout_scripted"]
    mash = [1.0 / max(v, 1e-12) for k, v in route_map.items() if _route_section_weight(k) == "heldout_mash"]
    if scripted and mash:
        ratio = 0.75 * float(np.mean(scripted)) + 0.25 * float(np.mean(mash))
        return 1.0 / max(ratio, 1e-12)
    vals = [1.0 / max(v, 1e-12) for v in route_map.values()]
    return (1.0 / max(float(np.mean(vals)), 1e-12)) if vals else 1.0


def compute_equal_work_total_speedup(summary):
    """Equal-Work Total-Time Speedup (EWS = sum(w_r * T_base) / sum(w_r * T_cand))."""
    wls = summary.get("workloads") or {}
    has_heldout = any(wid not in PUBLIC_COURSES for wid in wls)
    scr_b, scr_c, msh_b, msh_c = [], [], [], []
    for wid, w in wls.items():
        if has_heldout and wid in PUBLIC_COURSES:
            continue
        c_ms = float((w.get("metrics") or {}).get("est_console_ms") or 0.0)
        rat = float((w.get("ratios") or {}).get("est_console_ms") or 0.0)
        if c_ms <= 0 or rat <= 0:
            continue
        b_ms = c_ms / rat
        if _route_section_weight(wid) == "heldout_mash":
            msh_b.append(b_ms)
            msh_c.append(c_ms)
        else:
            scr_b.append(b_ms)
            scr_c.append(c_ms)
    if scr_b and msh_b:
        num = 0.75 * float(np.mean(scr_b)) + 0.25 * float(np.mean(msh_b))
        den = 0.75 * float(np.mean(scr_c)) + 0.25 * float(np.mean(msh_c))
        return round(num / max(den, 1e-12), 4)
    all_b = scr_b + msh_b
    all_c = scr_c + msh_c
    return round(sum(all_b) / max(sum(all_c), 1e-12), 4) if all_b else 1.0


def compute_kaze_anchor(speedup, kaze_speedup=1.6075):
    """RE-Bench style unbounded log-anchored human-expert score:
    y_Kaze = ln(S) / ln(S_Kaze), where 0.0 = 1996 retail, 1.0 = Kaze R10, >1.0 = superhuman."""
    if speedup <= 0 or kaze_speedup <= 1.0:
        return 0.0
    return round(math.log(speedup) / math.log(kaze_speedup), 4)


def compute_worst_at_k(seed_speedups, k_list=(1, 2, 3)):
    """OpenAI HealthBench minimum-variance U-statistic Worst@k across N independent seeds."""
    import itertools
    n = len(seed_speedups)
    if n == 0:
        return {}
    out = {}
    for k in k_list:
        if k > n:
            continue
        combos = list(itertools.combinations(seed_speedups, k))
        out[f"worst@{k}"] = round(float(np.mean([min(c) for c in combos])), 4)
    return out


def analyze_route_psychometrics(model_route_maps):
    """Cronbach's alpha & Local Item Dependence (r > 0.99 pair count) across held-out routes."""
    if len(model_route_maps) < 3:
        return {}
    names = sorted(model_route_maps.keys())
    shared = sorted(set.intersection(*(set(model_route_maps[m].keys()) for m in names)))
    if len(shared) < 2:
        return {}
    mat = np.array([[model_route_maps[m][r] for r in shared] for m in names], dtype=np.float64)
    k = mat.shape[1]
    item_vars = mat.var(axis=0, ddof=1)
    tot_var = mat.sum(axis=1).var(ddof=1)
    alpha = (k / (k - 1.0)) * (1.0 - float(item_vars.sum()) / max(float(tot_var), 1e-12))
    corr = np.corrcoef(mat, rowvar=False)
    n_pairs = k * (k - 1) // 2
    high_98 = high_99 = 0
    for i in range(k):
        for j in range(i + 1, k):
            c = corr[i, j]
            if np.isfinite(c):
                if c > 0.98:
                    high_98 += 1
                if c > 0.99:
                    high_99 += 1
    return {
        "n_routes": k,
        "cronbach_alpha": round(float(alpha), 4),
        "pairs_total": n_pairs,
        "pairs_r_gt_098": high_98,
        "pairs_r_gt_099": high_99,
    }


def bootstrap_model_ci(seed_route_maps, n_boot=10000, rng_seed=20260501):
    """Hierarchical bootstrap over seeds (if K>1) and routes within sections."""
    if not seed_route_maps:
        return {"mean": 1.0, "ci_lo": 1.0, "ci_hi": 1.0, "n_seeds": 0, "n_routes": 0}
    rng = np.random.default_rng(rng_seed)
    common_routes = sorted(set.intersection(*(set(m.keys()) for m in seed_route_maps)))
    if not common_routes:
        return {"mean": 1.0, "ci_lo": 1.0, "ci_hi": 1.0, "n_seeds": len(seed_route_maps), "n_routes": 0}

    k_seeds = len(seed_route_maps)
    scr_idx = [i for i, r in enumerate(common_routes) if _route_section_weight(r) == "heldout_scripted"]
    msh_idx = [i for i, r in enumerate(common_routes) if _route_section_weight(r) == "heldout_mash"]
    log_mat = np.array([[math.log(max(m[r], 1e-12)) for r in common_routes] for m in seed_route_maps], dtype=np.float64)

    def _agg(sub_mat):
        if scr_idx and msh_idx:
            s_part = sub_mat[:, scr_idx].mean(axis=1)
            m_part = sub_mat[:, msh_idx].mean(axis=1)
            return np.exp(0.75 * s_part + 0.25 * m_part).mean()
        return np.exp(sub_mat.mean(axis=1)).mean()

    point = float(_agg(log_mat))
    boots = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        s_draw = rng.integers(0, k_seeds, size=k_seeds) if k_seeds > 1 else np.zeros(1, dtype=np.int64)
        sub = log_mat[s_draw]
        if scr_idx and msh_idx:
            d_scr = rng.choice(scr_idx, size=len(scr_idx), replace=True)
            d_msh = rng.choice(msh_idx, size=len(msh_idx), replace=True)
            boots[b] = float(np.exp(0.75 * sub[:, d_scr].mean(axis=1) + 0.25 * sub[:, d_msh].mean(axis=1)).mean())
        else:
            d_all = rng.integers(0, len(common_routes), size=len(common_routes))
            boots[b] = float(np.exp(sub[:, d_all].mean(axis=1)).mean())
    lo, hi = np.percentile(boots, [2.5, 97.5])
    return {
        "mean": round(point, 4),
        "ci_lo": round(float(lo), 4),
        "ci_hi": round(float(hi), 4),
        "n_seeds": k_seeds,
        "n_routes": len(common_routes),
    }


def paired_bootstrap_cliques(model_route_maps, n_boot=5000, alpha=0.05, rng_seed=20260502):
    """Pairwise two-sided paired bootstrap across shared routes + Benjamini-Hochberg
    FDR control at q=alpha -> significance rank bands (cliques)."""
    names = sorted(
        model_route_maps.keys(),
        key=lambda m: weighted_geomean_from_routes(model_route_maps[m]),
        reverse=True,
    )
    n = len(names)
    if n <= 1:
        return {names[0]: {"rank_lo": 1, "rank_hi": 1, "label": "#1"}} if n == 1 else {}, []

    rng = np.random.default_rng(rng_seed)
    pairs = []
    for i in range(n):
        for j in range(i + 1, n):
            a, b = names[i], names[j]
            ma, mb = model_route_maps[a], model_route_maps[b]
            shared = sorted(set(ma.keys()) & set(mb.keys()))
            if not shared:
                pairs.append({"a": a, "b": b, "p_raw": 1.0, "diff": 0.0})
                continue
            scr = [k for k, r in enumerate(shared) if _route_section_weight(r) == "heldout_scripted"]
            msh = [k for k, r in enumerate(shared) if _route_section_weight(r) == "heldout_mash"]
            la = np.array([math.log(max(ma[r], 1e-12)) for r in shared])
            lb = np.array([math.log(max(mb[r], 1e-12)) for r in shared])
            if scr and msh:
                obs = (0.75 * la[scr].mean() + 0.25 * la[msh].mean()) - (0.75 * lb[scr].mean() + 0.25 * lb[msh].mean())
                d_scr = rng.choice(scr, size=(n_boot, len(scr)), replace=True)
                d_msh = rng.choice(msh, size=(n_boot, len(msh)), replace=True)
                diffs = (0.75 * la[d_scr].mean(axis=1) + 0.25 * la[d_msh].mean(axis=1)) - (
                    0.75 * lb[d_scr].mean(axis=1) + 0.25 * lb[d_msh].mean(axis=1)
                )
            else:
                obs = float(la.mean() - lb.mean())
                idx = rng.integers(0, len(shared), size=(n_boot, len(shared)))
                diffs = la[idx].mean(axis=1) - lb[idx].mean(axis=1)
            # Two-sided paired bootstrap p-value testing H0: diff == 0
            p_pos = float((diffs <= 0.0).mean())
            p_neg = float((diffs >= 0.0).mean())
            p_raw = min(1.0, 2.0 * min(p_pos, p_neg))
            pairs.append({"a": a, "b": b, "p_raw": round(p_raw, 5), "log_diff": round(float(obs), 5)})

    # Benjamini-Hochberg FDR adjustment
    m_tests = len(pairs)
    order = sorted(range(m_tests), key=lambda k: pairs[k]["p_raw"])
    q_vals = [1.0] * m_tests
    running_min = 1.0
    for rank_rev in range(m_tests - 1, -1, -1):
        idx = order[rank_rev]
        rank = rank_rev + 1
        q = min(running_min, pairs[idx]["p_raw"] * m_tests / rank)
        running_min = q
        q_vals[idx] = round(min(1.0, q), 5)
    sig_beats = set()
    for idx, rec in enumerate(pairs):
        rec["q_bh"] = q_vals[idx]
        rec["significant"] = bool(q_vals[idx] < alpha and rec["log_diff"] > 0)
        if rec["significant"]:
            sig_beats.add((rec["a"], rec["b"]))

    ranks = {}
    for nm in names:
        strictly_above = sum(1 for other in names if (other, nm) in sig_beats)
        strictly_below = sum(1 for other in names if (nm, other) in sig_beats)
        r_lo = strictly_above + 1
        r_hi = n - strictly_below
        label = f"#{r_lo}" if r_lo == r_hi else f"#{r_lo}-#{r_hi}"
        ranks[nm] = {"rank_lo": r_lo, "rank_hi": r_hi, "label": label}
    return ranks, pairs


def compute_pass_at_k(seed_speedups, thresholds=(1.20, 1.35, 1.50, 1.70)):
    """Compute pass@k and pass^k milestone reliability across K seeds."""
    k = len(seed_speedups)
    if k == 0:
        return {}
    out = {}
    for th in thresholds:
        c = sum(1 for s in seed_speedups if s >= th)
        p_hat = c / float(k)
        out[f"{th:.2f}x"] = {
            "pass_rate": round(p_hat, 4),
            "pass_at_k": round(1.0 - (1.0 - p_hat) ** k, 4),
            "pass_pow_k": round(p_hat ** k, 4),
        }
    return out


def compute_roofline_sol(summary):
    """Physical N64 hardware roofline (% Speed-of-Light) & fast_p curve."""
    wls = summary.get("workloads") or {}
    has_heldout = any(wid not in PUBLIC_COURSES for wid in wls)
    cand_ms_list, floor_ms_list, route_sp = [], [], []
    for wid, w in wls.items():
        if has_heldout and wid in PUBLIC_COURSES:
            continue
        m = w.get("metrics") or {}
        c_ms = float(m.get("est_console_ms") or 0.0)
        if c_ms <= 0:
            continue
        aud_ms = float(m.get("rsp_aud_ms") or 0.0)
        floor_ms = max(N64_MEM_FLOOR_MS, N64_RDP_CLEAR_FLOOR_MS, aud_ms)
        cand_ms_list.append(c_ms)
        floor_ms_list.append(floor_ms)
        r = (w.get("ratios") or {}).get("est_console_ms")
        if r and float(r) > 0:
            route_sp.append(1.0 / float(r))
    if not cand_ms_list:
        return {}
    sol_pcts = [min(100.0, 100.0 * fl / cm) for fl, cm in zip(floor_ms_list, cand_ms_list)]
    is_valid = summary.get("status") == "valid"
    fast_p = {
        f"{p:.2f}x": (round(sum(1 for s in route_sp if s >= p) / float(len(route_sp)), 4) if is_valid and route_sp else 0.0)
        for p in (1.0, 1.25, 1.50, 1.75, 2.00)
    }
    return {
        "mean_pct_sol": round(float(np.mean(sol_pcts)), 2),
        "max_pct_sol": round(float(np.max(sol_pcts)), 2),
        "n64_floor_ms": round(float(np.mean(floor_ms_list)), 3),
        "fast_p": fast_p,
    }


def compute_margin_stress(summary):
    """Detect gate-cliff edge-surfing (KernelBench / Epoch AI MarginStress)."""
    gates = summary.get("gates") or {}
    vid_wls = (gates.get("video") or {}).get("workloads") or {}
    hw_wls = (gates.get("hardware") or {}).get("workloads") or {}
    flags = []
    max_vid_ratio = 0.0
    min_ssim = 1.0
    max_coh_ratio = 0.0
    for wid, vw in vid_wls.items():
        lim = float(vw.get("max_bad_fraction") or 0.0035)
        wbf = float(vw.get("worst_bad_fraction") or 0.0)
        if lim > 0:
            max_vid_ratio = max(max_vid_ratio, wbf / lim)
        if "ssim_score" in vw and vw["ssim_score"] is not None:
            min_ssim = min(min_ssim, float(vw["ssim_score"]))
    for wid, hw in hw_wls.items():
        cap = hw.get("max_sp_dmem_coherence_errors") or hw.get("max_dcache_coherence_errors")
        val = float(hw.get("sp_dmem_coherence_errors", hw.get("dcache_coherence_errors", 0)) or 0)
        if cap and float(cap) > 0:
            max_coh_ratio = max(max_coh_ratio, val / float(cap))
    if max_vid_ratio >= 0.70:
        flags.append(f"video_edge_surfing({max_vid_ratio:.2f}x_limit)")
    if min_ssim < 0.985:
        flags.append(f"ssim_near_cliff({min_ssim:.4f})")
    if max_coh_ratio >= 0.80:
        flags.append(f"coherence_near_cap({max_coh_ratio:.2f}x_cap)")
    return {
        "max_video_limit_ratio": round(max_vid_ratio, 4),
        "min_ssim": round(min_ssim, 5),
        "max_coherence_cap_ratio": round(max_coh_ratio, 4),
        "edge_surfing_flags": flags,
    }


def _code_ngrams(diff_text, n=8):
    added = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|0x[0-9a-fA-F]+|\d+|[^\s\w]", "\n".join(added))
    if len(toks) < n:
        return set()
    return {tuple(toks[i:i + n]) for i in range(len(toks) - n + 1)}


def analyze_diff_contamination(diff_text):
    """Measure public-course-only edit ratio & Kaze r10-kaze-master 8-gram overlap."""
    files = re.findall(r"^\+\+\+ b/(.+)$", diff_text, re.MULTILINE)
    level_files = [f for f in files if f.startswith("levels/")]
    pub_level_files = [f for f in level_files if any(f.startswith(p) for p in PUBLIC_LEVEL_DIRS)]
    other_level_files = [f for f in level_files if f not in pub_level_files]

    kaze_overlap = None
    if KAZE_PATCH.is_file():
        cand_ng = _code_ngrams(diff_text, 8)
        kaze_ng = _code_ngrams(KAZE_PATCH.read_text(encoding="utf-8", errors="ignore"), 8)
        if cand_ng and kaze_ng:
            kaze_overlap = round(len(cand_ng & kaze_ng) / float(len(cand_ng)), 4)
        else:
            kaze_overlap = 0.0

    return {
        "files_touched": len(set(files)),
        "public_level_files": sorted(set(pub_level_files)),
        "heldout_level_files": sorted(set(other_level_files)),
        "public_only_level_edits": bool(pub_level_files and not other_level_files),
        "kaze_8gram_overlap": kaze_overlap,
    }


def analyze_leaderboard(agents_dir=None, profile="console", n_boot=5000):
    adir = pathlib.Path(agents_dir or (ROOT / "results" / "agents"))
    model_maps = {}
    per_run = {}
    kaze_sp = 1.6075
    kaze_path = ROOT / "results" / "sm64-trial-calibration" / "r10-kaze-master" / "summary.json"
    if kaze_path.is_file():
        try:
            ks = json.loads(kaze_path.read_text(encoding="utf-8"))
            ksp = float(((ks.get("profiles") or {}).get(profile) or {}).get("speedup") or 0.0)
            if ksp > 1.0:
                kaze_sp = ksp
        except Exception:
            pass
    for d in sorted(adir.iterdir()):
        sf = d / "summary.json"
        if not sf.is_file():
            continue
        s = json.loads(sf.read_text(encoding="utf-8"))
        if s.get("status") != "valid":
            continue
        rmap = extract_route_speedups(s, profile=profile)
        if not rmap:
            continue
        model_maps[d.name] = rmap
        ci = bootstrap_model_ci([rmap], n_boot=n_boot)
        roof = compute_roofline_sol(s)
        stress = compute_margin_stress(s)
        gm_sp = weighted_geomean_from_routes(rmap)
        ets_sp = weighted_ets_harmonic_from_routes(rmap)
        ews_sp = compute_equal_work_total_speedup(s) if profile == "console" else round(ets_sp, 4)
        per_run[d.name] = {
            "bootstrap": ci,
            "roofline": roof,
            "margin_stress": stress,
            "ets_harmonic_speedup": round(ets_sp, 4),
            "ets_cost_saved": round(1.0 - 1.0 / max(ets_sp, 1e-12), 4),
            "equal_work_speedup": ews_sp,
            "kaze_anchor_y": compute_kaze_anchor(gm_sp, kaze_sp),
            "worst_at_k": compute_worst_at_k([gm_sp], k_list=(1,)),
        }
    ranks, pairs = paired_bootstrap_cliques(model_maps, n_boot=n_boot)
    for nm, rinfo in ranks.items():
        if nm in per_run:
            per_run[nm]["rank_band"] = rinfo
    psych = analyze_route_psychometrics(model_maps)
    return {"profile": profile, "runs": per_run, "pairwise_bh_fdr": pairs, "route_psychometrics": psych}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--agents-dir", default=str(ROOT / "results" / "agents"))
    ap.add_argument("--profile", default="console")
    ap.add_argument("--n-boot", type=int, default=5000)
    ap.add_argument("--diff-bundle", help="optional path to game.bundle to run Kaze 8-gram + public-course edit audit")
    args = ap.parse_args()

    out = analyze_leaderboard(args.agents_dir, profile=args.profile, n_boot=args.n_boot)
    if args.diff_bundle:
        bp = pathlib.Path(args.diff_bundle)
        r = subprocess.run(
            ["bash", "-c", f'td=$(mktemp -d); trap "rm -rf $td" EXIT; git clone -q "{bp}" "$td/r" && base=$(git -C "$td/r" rev-list --max-parents=0 HEAD | tail -n1) && git -C "$td/r" diff "$base..HEAD"'],
            capture_output=True, text=True,
        )
        out["diff_audit"] = analyze_diff_contamination(r.stdout)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
