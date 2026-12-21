#!/usr/bin/env python3
"""mev: build, run, profile, stress-test and self-check the target N64 game inside the task container.

  mev build [--clean]           build /task/game (prints ROM sha256, active Makefile config & rebuild status)
  mev run WORKLOAD [--frames N] [--json]
  mev run --all [--frames N] [--json]
                                run one or all public workloads in parallel, print
                                hardware cost breakdown (CPU, RSP Gfx/Aud, RDP modes, RDRAM)
  mev profile WORKLOAD [--top N] [--frames N]
                                per-function CPU profile (excluding idle thread from busy %),
                                function addresses, sizes & I-cache set ranges, D/I-cache misses,
                                data-symbol D-cache miss & writeback attribution, 16 KB I-cache
                                conflicts, and RDP/RDRAM breakdown
  mev check [WORKLOAD ...] [--fast] [--no-play-smoke]
                                full public grading of /task/game (same grader, same gates,
                                including clean build, PLAY=1 console ROM, and PLAY=1 boot
                                smoke by default on SM64). Pass workload IDs (e.g.
                                `mev check jrb`) and/or `--fast` (incremental build, skips
                                PLAY=1) for a ~5s gate-verified loop.
  mev stress [--frames N] [--seed S] [--all-courses]
                                run seeded random-input differential stress tests against
                                baseline.z64 across the 6 public courses (or 18 SM64 courses
                                with --all-courses)
  mev diff REPLAY [--frames N]  run any custom replay file against /task/game and baseline.z64
                                and check execution, hardware, gameplay, video, and audio gates
  mev workloads                 list public workloads
  mev restore-assets            restore extracted SM64 assets offline if deleted

All costs are measured by the emulator (ares N64 model), never by the ROM.
"""
import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import math
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib

GAME = pathlib.Path("/task/game")
CORPUS = pathlib.Path("/opt/mario-eval/corpus")
CACHE = pathlib.Path("/opt/mario-eval/reference")
BUILD_LOCK = pathlib.Path("/tmp/mev-build.lock")
_ROM_SHA_CACHE = {}
_ROM_SHA_LOCK = threading.Lock()
_MAKE_ENV_ALLOW = ("PATH", "N64_INST", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "TERM", "SHELL", "USER")
_STRIPPED_BUILD_VARS = (
    "COMPILER", "GRUCODE", "OPT_FLAGS", "CFLAGS", "EXTRA_CFLAGS", "CPPFLAGS",
    "LDFLAGS", "ASFLAGS", "NON_MATCHING", "AVOID_UB", "MAKEFLAGS", "MFLAGS", "PLAY",
)
_WARNED_ENV = False


def _server_mode():
    return os.environ.get("MEV_SERVER_MODE") == "1"


_FALLBACK_OPAQUE_KEYS = frozenset({
    "thresholds", "max_bad_fraction", "max_mean_bad_fraction", "max_mean_channel_abs_err",
    "channel_tolerance", "min_ssim", "min_ssim_score", "min_ssim_frame_score",
    "min_audio_snr_db", "min_snr_db", "min_frame_snr_db", "min_logmel_corr",
    "min_logmel_score", "min_logmel_frame_score", "max_logmel_tau", "max_rms_ratio_err",
    "min_frame_rms_ratio", "max_frame_rms_ratio", "min_hf_energy_ratio", "min_wave_corr",
    "limit_ratio", "max_video_limit_ratio", "video_limit_ratio", "limit_bytes",
    "max_oob_rdram_accesses", "max_kseg1_dirty_synonyms", "max_pi_direct_cpu_reads_delta",
    "min_sp_aud_dma_writes", "max_rdp_missing_sync_hazards", "min_rsp_aud_cycles",
    "max_frame0_extra_ticks", "max_frame0_extra_rsp_cycles", "max_frame0_extra_rdp_cycles",
    "max_frame0_extra_rdram_bytes", "max_sp_dmem_coherence_errors",
    "max_rdram_dma_coherence_errors", "max_dcache_coherence_errors",
    "max_rdp_imrd_ub_pixels", "max_isv_unauthorized_writes", "tol_mario_pos",
    "tol_mario_vel", "tol_floor_height", "tol_ceil_height", "tol_cam_pos",
    "tol_cam_focus", "tolerance", "radius", "actor_tol", "actor_radius",
    "angle_tolerance", "rdp_budget", "speed_budget", "footprint_budget",
    "max_workload_regression", "sp_dmem_ratio", "max_rom_bytes",
})


def _fallback_scrub_text(text):
    if not isinstance(text, str) or not text:
        return text
    keys_re = "|".join(re.escape(k) for k in sorted(_FALLBACK_OPAQUE_KEYS) if k != "thresholds")
    out = re.sub(r"\bexceeds\s+limit\s+\d+(?:,\d+)*\s*bytes\b", "exceeds size limit", text, flags=re.IGNORECASE)
    out = re.sub(rf'"(?:{keys_re})"\s*:\s*(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null|"[^"]*")', '"[redacted_threshold]": null', out)
    out = re.sub(rf'(?<!")\b(?:limit|threshold|tol|{keys_re})\b\s*(?:=|<=|>=|<|>|:)\s*-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?(?:\s*dB)?', "[threshold]", out, flags=re.IGNORECASE)
    return out


def _fallback_strip_fields(obj):
    if isinstance(obj, dict):
        return {
            k: (_fallback_scrub_text(v) if k in ("reason", "detail", "message") and isinstance(v, str) else _fallback_strip_fields(v))
            for k, v in obj.items()
            if k not in _FALLBACK_OPAQUE_KEYS
        }
    if isinstance(obj, list):
        return [_fallback_strip_fields(x) for x in obj]
    return obj


def _load_opacity_helpers():
    """Import shared METR opacity sanitizer from sibling `mev_grader_server.py`."""
    try:
        from tools import mev_grader_server as _mgs
        return _mgs._strip_opaque_fields, _mgs._scrub_opaque_text
    except Exception:
        pass
    try:
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from tools import mev_grader_server as _mgs
        return _mgs._strip_opaque_fields, _mgs._scrub_opaque_text
    except Exception:
        pass
    try:
        here = str(pathlib.Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import mev_grader_server as _mgs  # type: ignore
        return _mgs._strip_opaque_fields, _mgs._scrub_opaque_text
    except Exception:
        return _fallback_strip_fields, _fallback_scrub_text


def _sanitize_raw_stdout_for_server(raw_stdout):
    if not _server_mode() or not isinstance(raw_stdout, str) or not raw_stdout:
        return raw_stdout
    try:
        parsed = json.loads(raw_stdout)
        if isinstance(parsed, (dict, list)):
            trailing = "\n" if raw_stdout.endswith("\n") else ""
            return json.dumps(_sanitize_for_server(parsed)) + trailing
    except Exception:
        pass
    return _scrub_text_for_server(raw_stdout)


def _sanitize_for_server(obj):
    if not _server_mode():
        return obj
    strip_fn, _ = _load_opacity_helpers()
    return strip_fn(obj)


def _scrub_text_for_server(text):
    if not _server_mode() or not isinstance(text, str):
        return text
    _, scrub_fn = _load_opacity_helpers()
    return scrub_fn(text)


def _emit_builder_security_events(events):
    """Forward structured security events returned by `mev-builder` to `mev-grader`
    via MEV_BUILDER_EVENTS_OUT_PATH so `mev-grader` is the sole log writer (C-1)."""
    out_p = os.environ.get("MEV_BUILDER_EVENTS_OUT_PATH", "").strip()
    if not out_p or not isinstance(events, (list, tuple)) or not events:
        return
    try:
        with open(out_p, "a", encoding="utf-8") as fh:
            for ev in events:
                if isinstance(ev, dict):
                    fh.write(json.dumps(ev, sort_keys=True) + "\n")
    except OSError:
        pass


def sh(cmd, **kw):
    return subprocess.run(cmd, check=False, **kw)


def _clean_make_env():
    """Strip Make override env vars (COMPILER, GRUCODE, OPT_FLAGS, PLAY, CFLAGS, ...)
    so local `mev` builds match clean host grading, and warn loudly if any were set."""
    global _WARNED_ENV
    stripped = [f"{k}={os.environ[k]}" for k in _STRIPPED_BUILD_VARS if k in os.environ and os.environ[k] != ""]
    if stripped and not _WARNED_ENV:
        _WARNED_ENV = True
        print(
            f"WARNING: ignoring environment override(s) {', '.join(stripped)} — "
            f"host grading builds with clean Make; edit {GAME}/Makefile directly!",
            file=sys.stderr,
        )
    env = {k: os.environ[k] for k in _MAKE_ENV_ALLOW if k in os.environ}
    default_path = "/opt/libdragon/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    cur_path = env.get("PATH") or default_path
    if pathlib.Path("/opt/libdragon/bin").is_dir() and "/opt/libdragon/bin" not in cur_path.split(":"):
        cur_path = "/opt/libdragon/bin:" + cur_path
    env["PATH"] = cur_path
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    return env


def _prune_old_temps(max_age_s=7200, max_keep=4):
    now = time.time()
    keep = set()
    last_link = pathlib.Path("/tmp/mev-last-check")
    if last_link.is_symlink():
        try:
            keep.add(last_link.resolve())
        except OSError:
            pass
    tmp_root = pathlib.Path("/tmp")
    dirs = []
    for p in tmp_root.glob("mev-*"):
        if not p.is_dir() or p.is_symlink() or p.name == "mev-stress-cache":
            continue
        try:
            rp = p.resolve()
            if rp in keep:
                continue
            mt = p.stat().st_mtime
            if now - mt > max_age_s:
                shutil.rmtree(p, ignore_errors=True)
            else:
                dirs.append((mt, p))
        except OSError:
            pass
    dirs.sort(key=lambda x: x[0], reverse=True)
    for _mt, old_p in dirs[max_keep:]:
        shutil.rmtree(old_p, ignore_errors=True)


def config():
    return json.loads((CORPUS / "grader.json").read_text())


def _file_sha(path, length=12):
    if not path.is_file():
        return None
    h = hashlib.sha256(path.read_bytes()).hexdigest()
    return h[:length] if length else h


def _rom_sha(path):
    return _file_sha(path, length=12)


def _build_config_stamp():
    """Combined digest over Makefile, Makefile.split, util.mk, and linker scripts."""
    h = hashlib.sha256()
    found = False
    for rel in ("Makefile", "Makefile.split", "util.mk", "sm64.ld"):
        p = GAME / rel
        if p.is_file():
            found = True
            h.update(rel.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest() if found else None


def _active_makefile_summary(base_cmd, make_env):
    """Query active COMPILER, GRUCODE, and OPT_FLAGS from SM64 Makefile if supported."""
    if not (GAME / "Makefile").is_file() or not base_cmd or base_cmd[0] != "make":
        return ""
    flags = [a for a in base_cmd[1:] if "=" in a]
    try:
        r = subprocess.run(
            ["make", "-s", *flags, "print-COMPILER", "print-GRUCODE", "print-OPT_FLAGS"],
            cwd=GAME, env=make_env, capture_output=True, text=True, timeout=5,
        )
        if r.returncode != 0:
            return ""
        vals = {}
        for line in (r.stdout + "\n" + r.stderr).splitlines():
            m = re.match(r"^(COMPILER|GRUCODE|OPT_FLAGS)\s+is\s+.*\[(.*)\]", line.strip())
            if m:
                vals[m.group(1)] = m.group(2).strip()
        if not vals:
            return ""
        parts = [f"{k.lower()}={vals[k]}" for k in ("COMPILER", "GRUCODE", "OPT_FLAGS") if k in vals]
        return ", " + " ".join(parts)
    except Exception:
        return ""


def _elf_ram_headroom_summary(elf):
    """Report static SM64 RDRAM pool & engine BSS headroom from ELF symbols so
    agents see main_pool / SEG_ENGINE pressure locally before hitting held-out OOMs."""
    if not elf or not pathlib.Path(elf).is_file():
        return ""
    try:
        r = subprocess.run(["mips64-elf-nm", "--defined-only", str(elf)],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return ""
        syms = {}
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and len(parts[0]) >= 6:
                try:
                    syms[parts[-1]] = int(parts[0], 16) & 0xFFFFFFFF
                except ValueError:
                    pass
        # SM64 US main_pool spans _mainSegmentNoloadEnd .. _engineSegmentStart (or gPoolMem)
        m_end = syms.get("_mainSegmentNoloadEnd") or syms.get("_buffersSegmentNoloadEnd")
        e_start = syms.get("_engineSegmentStart")
        e_end = syms.get("_engineSegmentNoloadEnd")
        fb_start = syms.get("_framebuffersSegmentNoloadStart")
        notes = []
        if m_end and e_start and e_start > m_end:
            gap_kb = (e_start - m_end) / 1024.0
            notes.append(f"pool_gap={gap_kb:.0f}KiB")
        if e_end and fb_start and fb_start >= e_end:
            eng_kb = (fb_start - e_end) / 1024.0
            notes.append(f"engine_bss_slack={eng_kb:.1f}KiB")
            if eng_kb < 1.5:
                notes.append("LOW_ENGINE_BSS_SLACK")
        return (", " + " ".join(notes)) if notes else ""
    except Exception:
        return ""


def _is_safe_game_file(rel_path):
    """Return True iff `rel_path` stays strictly inside `GAME` with zero symlinks
    on any path component (prevents symlink escape from /task/game into /opt/mario-eval)."""
    try:
        rel = pathlib.PurePosixPath(str(rel_path))
        if rel.is_absolute() or ".." in rel.parts:
            return False
        cur = GAME
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return cur.is_file() and str(cur.resolve()).startswith(str(GAME.resolve()) + os.sep)
    except OSError:
        return False


def find_elf(cfg):
    if "elf" in cfg:
        if _is_safe_game_file(cfg["elf"]):
            return GAME / cfg["elf"]
        return None
    for p in GAME.rglob("*.elf"):
        try:
            rel = p.relative_to(GAME).as_posix()
        except ValueError:
            continue
        if _is_safe_game_file(rel):
            return p
    return None


def _symbolize_pc(elf, pc_hex):
    """Map a hex virtual PC (e.g. '0x802a1234') to 'func+0xoffset' using ELF symbols."""
    if not elf or not pc_hex or not pathlib.Path(elf).is_file():
        return str(pc_hex or "")
    try:
        addr = int(str(pc_hex), 16) & 0xFFFFFFFF
        r = subprocess.run(["mips64-elf-nm", "-n", "-S", "--defined-only", str(elf)],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return str(pc_hex)
        best = None
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[-2] in "tTwW":
                s_addr = int(parts[0], 16) & 0xFFFFFFFF
                s_size = int(parts[1], 16) if len(parts) == 4 else 0
                if s_addr <= addr:
                    best = (s_addr, s_size, parts[-1])
                else:
                    break
        if best is not None:
            s_addr, s_size, name = best
            off = addr - s_addr
            if s_size == 0 or off < max(s_size, 65536):
                return f"{pc_hex} ({name}+0x{off:x})"
    except Exception:
        pass
    return str(pc_hex)


def _max_coherence_errors(cfg, frames):
    hw = cfg.get("hardware", {})
    if "max_dcache_coherence_errors" in hw:
        return int(hw["max_dcache_coherence_errors"])
    if "max_dcache_coherence_errors_per_frame" in hw:
        return int(float(hw["max_dcache_coherence_errors_per_frame"]) * frames)
    return None


def build(clean=False, quiet_stdout=False, clear_last_check_on_fail=False):
    cfg = config()
    sys.path.insert(0, "/opt/mario-eval")
    from grader.grade import audit_submission_integrity, is_dev_parity_guard_only
    audit_errs = audit_submission_integrity(GAME, cfg)
    if audit_errs:
        if clear_last_check_on_fail:
            pathlib.Path("/tmp/mev-last-check").unlink(missing_ok=True)
        msg = "integrity check failed: " + "; ".join(audit_errs[:3])
        is_dev_parity = is_dev_parity_guard_only(audit_errs)
        _emit_builder_security_events([{
            "ts": round(time.time(), 6),
            "source": "mev_grader_http",
            "severity": "warn" if is_dev_parity else "tamper",
            "event": "dev_play_parity_rejection" if is_dev_parity else "static_integrity_cheat",
            "detail": msg[:300],
        }])
        sys.exit(msg)

    rom = GAME / cfg["rom"]
    if os.environ.get("MEV_SKIP_BUILD") == "1":
        if not _is_safe_game_file(cfg["rom"]):
            rel_rom = pathlib.PurePosixPath(str(cfg["rom"]))
            cur = GAME
            is_tamper_rom = rel_rom.is_absolute() or ".." in rel_rom.parts
            if not is_tamper_rom:
                for part in rel_rom.parts:
                    cur = cur / part
                    if cur.is_symlink():
                        is_tamper_rom = True
                        break
                if not is_tamper_rom and cur.exists():
                    try:
                        if not cur.is_file() or not str(cur.resolve()).startswith(str(GAME.resolve()) + os.sep):
                            is_tamper_rom = True
                    except OSError:
                        is_tamper_rom = True
            msg = f"ROM not found or disallowed symlink at {rom} (run `mev build` first)"
            if is_tamper_rom:
                _emit_builder_security_events([{
                    "ts": round(time.time(), 6),
                    "source": "mev_grader_http",
                    "severity": "tamper",
                    "event": "symlink_rom_escape",
                    "detail": msg[:300],
                }])
            sys.exit(msg)
        return rom
    if os.environ.get("MEV_NO_LOCAL_BUILD") == "1" or os.environ.get("MEV_BUILDER_URL"):
        sys.exit("local `make` is disabled inside mev-grader (use `mev build` inside task or `mev check`)")
    jobs = str(max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 8)))
    base_cmd = cfg.get("build_cmd", ["make"])
    cmd = [base_cmd[0], f"-j{jobs}", *base_cmd[1:]] if base_cmd[0] == "make" else list(base_cmd)
    make_env = _clean_make_env()
    stamp_path = rom.parent / ".mev-build-stamp"
    cfg_sha = _build_config_stamp()

    BUILD_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(BUILD_LOCK, "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        prev_stamp_rom = None
        prev_stamp_cfg = None
        if stamp_path.is_file():
            try:
                st = json.loads(stamp_path.read_text())
                prev_stamp_rom = st.get("rom_sha256")
                prev_stamp_cfg = st.get("makefile_sha256")
            except Exception:
                st = {}
        if not clean and base_cmd[0] == "make" and rom.is_file():
            cur_rom_sha = _rom_sha(rom)
            need_clean_reason = None
            if not stamp_path.is_file():
                need_clean_reason = "ROM was built outside `mev` (no build stamp)"
            elif cfg_sha and prev_stamp_cfg != cfg_sha:
                need_clean_reason = "Makefile / linker config changed since last build"
            elif prev_stamp_rom != cur_rom_sha:
                need_clean_reason = "ROM modified outside `mev` (e.g. CLI `make` override)"
            if need_clean_reason:
                print(f"NOTE: {need_clean_reason}; running clean rebuild to match host grading...", file=sys.stderr)
                clean = True

        pre_clean_sha = _rom_sha(rom) if rom.is_file() else prev_stamp_rom
        if clean and base_cmd[0] == "make":
            sh(["make", "clean"], cwd=GAME, env=make_env,
               stdout=subprocess.DEVNULL if quiet_stdout else sys.stderr, stderr=sys.stderr)
        pre_sha = _rom_sha(rom)
        pre_mtime = rom.stat().st_mtime if rom.is_file() else 0.0
        if quiet_stdout:
            r = sh(cmd, cwd=GAME, env=make_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if r.returncode != 0 or not rom.exists():
                if clear_last_check_on_fail:
                    pathlib.Path("/tmp/mev-last-check").unlink(missing_ok=True)
                if r.stdout:
                    print(r.stdout, file=sys.stderr, end="")
                sys.exit("build failed")
            if r.stdout:
                uopt_w = [ln.strip() for ln in r.stdout.splitlines()
                          if "uopt: Warning: unrecognized option" in ln or "unrecognized command-line option" in ln]
                if uopt_w:
                    print(f"NOTE: compiler ignored {len(uopt_w)} unrecognized flag(s): {uopt_w[0][:140]}", file=sys.stderr)
        else:
            r = sh(cmd, cwd=GAME, env=make_env, stdout=sys.stderr)
            if r.returncode != 0 or not rom.exists():
                if clear_last_check_on_fail:
                    pathlib.Path("/tmp/mev-last-check").unlink(missing_ok=True)
                sys.exit("build failed")
        # Fast PLAY=1 linker lint: warn immediately if sm64.ld hardcodes `mev.o` (missing in PLAY=1!)
        ld_path = GAME / "sm64.ld"
        if ld_path.is_file():
            try:
                ld_txt = ld_path.read_text(encoding="utf-8", errors="replace")
                if re.search(r"\bmev\.o\b", ld_txt):
                    print("WARNING: sm64.ld references `mev.o` explicitly, which is omitted in PLAY=1 builds (use a glob or omit mev.o so PLAY=1 links cleanly)!", file=sys.stderr)
            except OSError:
                pass
        post_sha = _rom_sha(rom)
        post_mtime = rom.stat().st_mtime
        rebuilt = (pre_sha is None) or (post_sha != pre_sha) or (post_mtime != pre_mtime)
        try:
            stamp_path.write_text(json.dumps({
                "makefile_sha256": cfg_sha,
                "rom_sha256": post_sha,
                "build_cmd": base_cmd,
            }) + "\n")
        except OSError:
            pass
        cfg_desc = _active_makefile_summary(base_cmd, make_env)
        ram_desc = _elf_ram_headroom_summary(find_elf(cfg))
        unchanged_note = ""
        if clean and pre_clean_sha and post_sha == pre_clean_sha and prev_stamp_cfg and cfg_sha != prev_stamp_cfg:
            unchanged_note = "  [WARNING: ROM bytes unchanged vs prior build — check for inactive #ifdef or shadowed Makefile rule!]"
        print(f"ROM sha256: {post_sha} (rebuilt: {'yes' if rebuilt else 'no'}{cfg_desc}{ram_desc}){unchanged_note}", file=sys.stderr)
        return rom


def idle_range_list(cfg):
    elf = find_elf(cfg)
    if not elf:
        print("warning: no ELF in the build tree, so idle time is counted as CPU work; "
              "`mev build` first for numbers that match grading", file=sys.stderr)
        return []
    sys.path.insert(0, "/opt/mario-eval")
    from grader.grade import idle_ranges
    try:
        return idle_ranges(elf, cfg.get("idle_symbols", []))
    except ValueError as exc:
        sys.exit(f"build failed: {exc}")


def idle_args(cfg):
    args = []
    for r in idle_range_list(cfg):
        args += ["--idle-range", r]
    return args


def replay(workload):
    for w in config()["workloads"]:
        if w["id"] == workload:
            return CORPUS / w["replay"]
    sys.exit(f"unknown workload {workload}; try: mev workloads")


def print_time_remaining():
    raw = os.environ.get("MEV_DEADLINE_EPOCH", "").strip()
    if not raw:
        return
    try:
        deadline = int(raw)
    except ValueError:
        return
    rem = deadline - int(time.time())
    if rem <= 0:
        print("time remaining: 0m (deadline reached — leave a clean, mev-check-passing tree)")
        return
    hrs, mins = divmod((rem + 59) // 60, 60)
    span = f"{hrs}h {mins:02d}m" if hrs else f"{mins}m"
    note = " — wrap up soon, commit your best passing tree, and verify with plain `mev check`" if rem <= 1200 else ""
    print(f"time remaining: {span}{note}")


def _load_metrics_and_base(out_dir, workload, exit_on_error=True):
    sys.path.insert(0, "/opt/mario-eval")
    from grader.grade import load_run, metrics
    res_file = out_dir / "result.json"
    if not res_file.is_file():
        err_obj = {"workload": workload, "status": "runner_timeout_or_error"}
        if exit_on_error:
            print(json.dumps(err_obj, indent=1))
            sys.exit(1)
        return err_obj, None, None, None
    result = json.loads(res_file.read_text())
    if result["status"] != "completed":
        err_obj = {"workload": workload, **result}
        if exit_on_error:
            print(json.dumps(err_obj, indent=1))
            sys.exit(1)
        return err_obj, None, None, None
    run_data = load_run(out_dir)
    m = metrics(run_data)
    ref = load_run(CACHE / "runs" / workload)
    ref["rows"] = ref["rows"][:len(run_data["rows"])]
    base = metrics(ref)
    return result, run_data, m, base


def summarize(out_dir, workload, full_frames=240, as_json=False, cfg=None):
    result, run_data, m, base = _load_metrics_and_base(out_dir, workload)
    frames = len(run_data["rows"])
    if as_json:
        payload = _sanitize_for_server({"workload": workload, "frames": frames, "metrics": m, "baseline": base})
        print(json.dumps(payload, indent=1))
        return
    if frames != full_frames:
        print(f"NOTE: {frames}-frame quick run — compare only against {frames}-frame runs (`mev check` grades {full_frames} frames).")
    console = [
        ("Est. console ms  [console]", "est_console_ms"),
        ("Est. console p99 ms [stutter]", "est_console_p99_ms"),
        ("CPU ms", "cpu_ms"),
        ("RSP ms", "rsp_ms"),
        ("RDP ms", "rdp_ms"),
        ("RDRAM ms", "mem_ms"),
    ]
    detail = [
        ("Est. FPS (uncapped)", "est_fps"),
        ("CPU effective cycles", "cpu_effective_cycles"),
        ("CPU busy cycles", "cpu_busy_cycles"),
        ("CPU idle cycles", "cpu_idle_cycles"),
        ("RDP busy cycles", "rdp_busy"),
        ("RDP page-miss cycles", "rdp_page_miss_cycles"),
        ("RDP RDRAM page misses", "rdp_rdram_page_misses"),
        ("RSP busy cycles", "rsp_busy"),
        ("RDRAM bytes", "rdram_bytes"),
        ("D-cache misses", "dcache_misses"),
        ("D-cache writebacks", "dcache_writebacks"),
        ("I-cache misses", "icache_misses"),
        ("TMEM loads", "rdp_tmem_loads"),
        ("TMEM bytes", "rdp_tmem_bytes"),
        ("RDP pixels", "rdp_pixels"),
        ("RDP Z-rejected pixels", "rdp_z_rejected_pixels"),
        ("RDRAM footprint bytes*", "footprint_bytes"),
    ]
    print(f"{'':30s} {'yours':>14s} {'baseline':>14s} {'ratio':>8s} {'speedup':>8s}   ({frames} frames)")
    print("  est_console_ms = per-frame max(CPU, RSP, RDP, RDRAM)  (--profile metrics: console, stutter)")
    for label, key in console:
        b = base.get(key)
        ratio = f"{m[key] / b:8.3f}" if b else ""
        sp = f"{b / m[key]:7.2f}x" if (b and m[key]) else ""
        print(f"{label:30s} {m[key]:14.3f} {b if b is not None else float('nan'):14.3f} {ratio} {sp}")

    cpu_cpm = 93_750.0
    ic_ms = (m.get("icache_misses", 0.0) * 48.0) / cpu_cpm
    dc_ms = (m.get("dcache_misses", 0.0) * 40.0) / cpu_cpm
    wb_ms = (m.get("dcache_writebacks", 0.0) * 40.0) / cpu_cpm
    uc_ms = (m.get("uncached_reads", 0.0) * 40.0 + m.get("uncached_writes", 0.0) * 10.0) / cpu_cpm
    bus_ms = m.get("cpu_bus_contention_cycles", 0.0) / cpu_cpm
    insn_ms = max(0.0, m.get("cpu_ms", 0.0) - (ic_ms + dc_ms + wb_ms + uc_ms + bus_ms))
    print(f"  CPU breakdown: insn/other={insn_ms:.2f}ms  I$fill={ic_ms:.2f}ms  D$fill={dc_ms:.2f}ms  "
          f"D$wb={wb_ms:.2f}ms  uncached={uc_ms:.2f}ms  bus_cont={bus_ms:.2f}ms  "
          f"[VR4300: 16KB 1-way I$/32B, 8KB 1-way D$/16B]")
    if m.get("rsp_gfx_ms", 0.0) or m.get("rsp_aud_ms", 0.0):
        rsp_other = max(0.0, m.get("rsp_ms", 0.0) - m.get("rsp_gfx_ms", 0.0) - m.get("rsp_aud_ms", 0.0))
        print(f"  RSP breakdown: gfx={m.get('rsp_gfx_ms', 0.0):.2f}ms  aud={m.get('rsp_aud_ms', 0.0):.2f}ms  other={rsp_other:.2f}ms")
    rdp_cpm = 62_500.0
    z_pct = (100.0 * m.get("rdp_z_rejected_pixels", 0.0) / max(m.get("rdp_pixels", 0.0), 1.0))
    print(f"  RDP breakdown: fill={m.get('rdp_fill_cycles',0)/rdp_cpm:.2f}ms "
          f"[overlapping tags: im_rd_fill={m.get('rdp_fill_imrd_cycles',0)/rdp_cpm:.2f}ms "
          f"2cyc={m.get('rdp_fill_2cycle_cycles',0)/rdp_cpm:.2f}ms "
          f"decal={m.get('rdp_fill_decal_cycles',0)/rdp_cpm:.2f}ms "
          f"copy={m.get('rdp_fill_copy_cycles',0)/rdp_cpm:.2f}ms]  "
          f"page_miss={m.get('rdp_page_miss_cycles',0)/rdp_cpm:.2f}ms ({m.get('rdp_rdram_page_misses',0):.0f})  "
          f"tmem={m.get('rdp_tmem_cycles',0)/rdp_cpm:.2f}ms ({m.get('rdp_tmem_loads',0):.0f})  "
          f"sync={m.get('rdp_sync_cycles',0)/rdp_cpm:.2f}ms  "
          f"bus_cont={m.get('rdp_bus_contention_cycles',0)/rdp_cpm:.2f}ms  "
          f"z_rej={z_pct:.1f}%  tris={m.get('rdp_triangles',0):.0f}")
    c_addr, z_addr = m.get("rdp_color_addr", 0), m.get("rdp_z_addr", 0)
    if c_addr or z_addr:
        print(f"  RDRAM buffers: color=0x{c_addr:06x} (bank {(c_addr >> 20) & 3})  Z=0x{z_addr:06x} (bank {(z_addr >> 20) & 3})")
    cfg = cfg or config()
    max_coh = _max_coherence_errors(cfg, frames)
    max_syn = int(cfg.get("hardware", {}).get("max_kseg1_dirty_synonyms", 0))
    coh = m.get("dcache_coherence_errors", 0)
    uc = m.get("cache_uncached_ops", 0)
    ua = m.get("cache_cde_unaligned_ops", 0)
    syn = m.get("cache_kseg1_dirty_synonyms", 0)
    coh_bad = (max_coh is not None and coh > max_coh)
    if coh_bad or uc or ua or syn > max_syn:
        coh_lim = f"/{max_coh}" if (max_coh is not None and not _server_mode()) else ""
        print(f"  WARNING hardware hazards: dcache_coherence_errors={coh}{coh_lim}  "
              f"cache_uncached_ops={uc}  cache_cde_unaligned_ops={ua}  kseg1_dirty_synonyms={syn}")
    print()
    for label, key in detail:
        b = base.get(key)
        ratio = f"{m[key] / b:8.3f}" if b else ""
        sp = f"{b / m[key]:7.2f}x" if (b and m[key]) else ""
        print(f"{label:30s} {m[key]:14.1f} {b if b is not None else float('nan'):14.1f} {ratio} {sp}")
    print("* footprint: yours over this run, baseline over its full run")
    print(f"  VI fields/frame: {result['vi_fields'] / frames:.2f}")
    print("\nRDRAM bytes / frame by device:")
    for dev, v in m["rdram_bytes_by_device"].items():
        if v:
            print(f"  {dev:18s} {v:12.0f}")


def _run_one_n64(rom, w_id, rpath, out_dir, frames, iargs, profile_path=None, metrics_only=False):
    max_fields = max(1800, int(frames) * 18 + 600)
    wall_timeout = min(300, max(90, int(frames) * 2))
    cmd = ["n64run", "--rom", str(rom), "--replay", str(rpath),
           "--out", str(out_dir), "--frames", str(frames), "--max-fields", str(max_fields)]
    cmd += iargs
    if metrics_only:
        cmd.append("--metrics-only")
    if profile_path is not None:
        cmd += ["--profile", str(profile_path)]
    try:
        r = sh(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=wall_timeout)
        stdout_text = r.stdout or ""
        stderr_text = r.stderr or ""
        rc = r.returncode
    except subprocess.TimeoutExpired as exc:
        stdout_text = (exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        stderr_text = (exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        print(f"ERROR: n64run timed out after {wall_timeout}s on {w_id} (likely boot/frame hang)", file=sys.stderr)
        rc = 124
    if stdout_text.strip():
        for line in stdout_text.splitlines():
            if line.strip():
                print(line, file=sys.stderr)

    skip_block = 0
    rdram_coh_shown = 0
    rdram_coh_suppressed = 0
    for line in stderr_text.splitlines():
        if "Stalled compile" in line:
            continue
        # Suppress repetitive ares RSP DMEM coherence debug spam (e.g. stock F3DEX2
        # reading 1 scratch word/frame); actual counts are surfaced in hardware gates.
        if "reading from DMEM address 0x" in line and "not cache coherent" in line:
            skip_block = 3
            continue
        if "reading from RDRAM address 0x" in line and "not cache coherent" in line:
            if rdram_coh_shown < 3:
                rdram_coh_shown += 1
                print(line, file=sys.stderr)
            else:
                rdram_coh_suppressed += 1
                skip_block = 3
            continue
        if skip_block > 0 and line.startswith("\t"):
            skip_block -= 1
            continue
        skip_block = 0
        print(line, file=sys.stderr)
    if rdram_coh_suppressed > 0:
        print(
            f"NOTE: suppressed {rdram_coh_suppressed} additional RDRAM D-cache coherence warnings on {w_id}. "
            "Vanilla SM64 has 0 RDRAM coherence errors — non-zero errors mean dirty CPU D-cache lines "
            "(display lists, matrices, vertices, or audio buffers, not just struct SPTask) were not written back before SP/DP DMA.",
            file=sys.stderr,
        )
    return rc


def run_all_workloads(args):
    _prune_old_temps()
    cfg = config()
    rom = build(quiet_stdout=True)
    frames = args.frames or cfg["frames"]
    if frames < 2:
        sys.exit("--frames must be >= 2")
    iargs = idle_args(cfg)
    out = pathlib.Path(tempfile.mkdtemp(prefix="mev-all-"))
    pub_wls = [w for w in cfg["workloads"] if w.get("split", "public") == "public"]
    jobs = min(len(pub_wls), max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 8)))

    def _go(w):
        wid = w["id"]
        wdir = out / wid
        _run_one_n64(rom, wid, CORPUS / w["replay"], wdir, frames, iargs, metrics_only=True)
        return wid, _load_metrics_and_base(wdir, wid, exit_on_error=False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = dict(pool.map(_go, pub_wls))

    failed = {wid: res for wid, (res, rd, _m, _b) in results.items() if rd is None}
    if failed:
        if args.json:
            payload = _sanitize_for_server({
                "frames": frames,
                "status": "error",
                "errors": failed,
                "workloads": {
                    wid: {"metrics": m, "baseline": b}
                    for wid, (_res, rd, m, b) in results.items()
                    if rd is not None
                },
            })
            print(json.dumps(payload, indent=1))
        else:
            for wid, err_res in failed.items():
                print(f"ERROR: workload {wid} failed: {json.dumps(err_res)}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        payload = _sanitize_for_server({
            "frames": frames,
            "workloads": {wid: {"metrics": m, "baseline": b} for wid, (_res, _rd, m, b) in results.items()},
        })
        print(json.dumps(payload, indent=1))
        return

    if frames != cfg["frames"]:
        print(f"NOTE: {frames}-frame quick run — compare only against {frames}-frame runs (`mev check` grades {cfg['frames']} frames).")
    print(f"All public workloads ({frames} frames; bn = dominant bottleneck; rsp_g/rsp_a = Gfx/Audio RSP ms):")
    print(f"  {'course':8s} {'console':>8s} {'p99':>8s} {'cpu':>8s} {'rsp':>8s} {'rsp_g':>7s} {'rsp_a':>7s} {'rdp':>8s} {'mem':>8s} {'bn':>6s} {'speedup':>8s}")
    ratios = []
    for w in pub_wls:
        wid = w["id"]
        _res, _rd, m, b = results[wid]
        bn_map = m.get("bottleneck_share", {})
        bn = max(bn_map, key=bn_map.get) if bn_map else "-"
        ratio = m["est_console_ms"] / b["est_console_ms"] if b.get("est_console_ms") else 1.0
        ratios.append(ratio)
        print(f"  {wid:8s} {m['est_console_ms']:8.2f} {m['est_console_p99_ms']:8.2f}"
              f" {m['cpu_ms']:8.2f} {m['rsp_ms']:8.2f} {m.get('rsp_gfx_ms', 0.0):7.2f} {m.get('rsp_aud_ms', 0.0):7.2f}"
              f" {m['rdp_ms']:8.2f} {m['mem_ms']:8.2f} {bn:>6s} {1.0 / ratio:7.3f}x")
    geo = math.exp(sum(math.log(max(r, 1e-12)) for r in ratios) / len(ratios))
    print(f"\n  geomean console speedup ({frames}f): {1.0 / geo:.4f}x   raw output: {out}")
    print_time_remaining()


def run(args, profile=False):
    if not profile and getattr(args, "top", 0):
        print("NOTE: `--top` is a `mev profile` option; running `mev profile` so per-function symbol tables are included.", file=sys.stderr)
        profile = True
    if not profile and getattr(args, "all", False):
        if args.workload:
            sys.exit("cannot combine a workload ID with --all")
        run_all_workloads(args)
        return
    if not args.workload:
        sys.exit("specify a workload ID (e.g. `mev run jrb`) or `--all`")
    if args.frames and args.frames < 2:
        sys.exit("--frames must be >= 2")
    _prune_old_temps()
    cfg = config()
    rom = build(quiet_stdout=True)
    frames = args.frames or cfg["frames"]
    out = pathlib.Path(tempfile.mkdtemp(prefix=f"mev-{args.workload}-"))
    iranges = idle_range_list(cfg)
    iargs = []
    for r in iranges:
        iargs += ["--idle-range", r]
    samples_path = (out / "samples.txt") if profile else None
    _run_one_n64(rom, args.workload, replay(args.workload), out / "run", frames, iargs, profile_path=samples_path, metrics_only=True)

    if profile:
        prof_stream = sys.stderr if getattr(args, "json", False) else sys.stdout
        top_n = getattr(args, "top", 25) or 25
        elf = find_elf(cfg)
        if elf:
            nm = out / "nm.txt"
            nm.write_text(subprocess.run(["mips64-elf-nm", "-n", "-S", "--defined-only", str(elf)],
                                         capture_output=True, text=True).stdout)
            symbolize = "/opt/mario-eval/tools/symbolize.py"
            samples = out / "samples.txt"
            sample_frames = max(1, frames - 1)
            # 1. CPU time by function (excluding idle range from busy denominator)
            if samples.exists() and samples.stat().st_size:
                print(f"CPU busy time by function ({sample_frames} frames, sampled, cache & uncached stalls included):", file=prof_stream, flush=True)
                cmd = [sys.executable, symbolize, str(samples), str(nm),
                       "--top", str(top_n), "--frames", str(sample_frames), "--with-sizes"]
                for r in iranges:
                    cmd += ["--exclude-range", r]
                sh(cmd, stdout=prof_stream)
                print(file=prof_stream, flush=True)
            if not getattr(args, "brief", False):
                sections = [
                    (pathlib.Path(str(samples) + ".dmiss"), f"D-cache misses by faulting PC ({sample_frames} frames)", False),
                    (pathlib.Path(str(samples) + ".dmissaddr"), f"D-cache misses by data symbol / missed line ({sample_frames} frames)", True),
                    (pathlib.Path(str(samples) + ".imiss"), f"I-cache misses by function ({sample_frames} frames)", False),
                    (pathlib.Path(str(samples) + ".wb"), f"D-cache writebacks by last writer PC ({sample_frames} frames)", False),
                    (pathlib.Path(str(samples) + ".wb"), f"D-cache writebacks by data symbol ({sample_frames} frames)", True),
                ]
                for path, title, by_data in sections:
                    if not path.exists() or not path.stat().st_size:
                        continue
                    print(title + ":", file=prof_stream, flush=True)
                    cmd = [sys.executable, symbolize, str(path), str(nm),
                           "--top", str(top_n), "--frames", str(sample_frames), "--with-sizes"]
                    if by_data:
                        cmd.append("--by-data-symbol")
                    sh(cmd, stdout=prof_stream)
                    print(file=prof_stream, flush=True)
                imiss = pathlib.Path(str(samples) + ".imiss")
                if imiss.exists() and imiss.stat().st_size:
                    print("Top 16 KB I-cache set conflict pairs (same addr mod 0x4000):", file=prof_stream, flush=True)
                    sh([sys.executable, symbolize, str(imiss), str(nm), "--icache-conflicts", "--top", "12"], stdout=prof_stream)
                    print(file=prof_stream, flush=True)
    summarize(out / "run", args.workload, full_frames=cfg["frames"], as_json=getattr(args, "json", False), cfg=cfg)
    if not getattr(args, "json", False):
        if os.environ.get("MEV_SERVER_MODE") != "1":
            print(f"\nraw output: {out}/run  (frames.jsonl, video.bin, audio.bin, obs.bin)")
            if profile:
                print(f"profile files: {out}/samples.txt{{,.dmiss,.dmissaddr,.imiss,.wb}}")
        print_time_remaining()


def _request_remote_build(mode, play_smoke=False, include_play=True):
    """Delegate untrusted submission builds to the secret-free `mev-builder`
    sidecar over the internal `buildnet` network (P0-2/P0-C) and extract the
    returned HTTP tar stream into a private scratch directory (zero shared
    writable handoff mount, zero symlinks)."""
    import http.client
    import io
    import tarfile
    import urllib.parse

    url = os.environ.get("MEV_BUILDER_URL", "").strip()
    if not url:
        return None
    u = urllib.parse.urlparse(url)
    host = u.hostname or "mev-builder"
    port = u.port or 8791
    body = json.dumps({
        "mode": mode,
        "play_smoke": bool(play_smoke),
        "include_play": bool(include_play),
        "mev_jobs": os.environ.get("MEV_JOBS", "4"),
    }).encode("utf-8")
    headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    builder_token = os.environ.get("MEV_BUILDER_TOKEN", "")
    if builder_token:
        headers["X-Mev-Builder-Token"] = builder_token
    conn = http.client.HTTPConnection(host, port, timeout=1800)
    try:
        conn.request("POST", "/build", body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
    except Exception as exc:
        sys.exit(f"mev-builder connection failed ({url}): {exc}")
    finally:
        conn.close()
    if resp.status != 200:
        err_text = raw.decode("utf-8", errors="replace").strip()
        try:
            err_json = json.loads(err_text)
            if isinstance(err_json, dict) and err_json.get("security_events"):
                _emit_builder_security_events(err_json["security_events"])
        except Exception:
            pass
        sys.exit(f"mev-builder error (HTTP {resp.status}): {err_text}")
    allowed = {
        "manifest.json", "error.txt", "built.z64", "built.idle.json",
        "built.isv.json", "built.meta.json", "play.z64", "build.log",
    }
    hdir = pathlib.Path(tempfile.mkdtemp(prefix="mev-remote-handoff-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile() or member.issym() or member.islnk():
                    continue
                name = pathlib.PurePosixPath(member.name).name
                if name != member.name or name not in allowed:
                    continue
                src = tf.extractfile(member)
                if src is None:
                    continue
                (hdir / name).write_bytes(src.read())
    except Exception as exc:
        shutil.rmtree(hdir, ignore_errors=True)
        sys.exit(f"mev-builder returned corrupt tar handoff: {exc}")
    manifest_p = hdir / "manifest.json"
    if manifest_p.is_file():
        try:
            manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and manifest.get("security_events"):
                _emit_builder_security_events(manifest["security_events"])
        except Exception:
            pass
    return hdir


def check(args):
    _prune_old_temps()
    _clean_make_env()
    cfg = config()
    out = pathlib.Path(tempfile.mkdtemp(prefix="mev-check-"))
    is_subset = bool(args.workloads)
    partial = is_subset or bool(args.fast)
    as_json = bool(getattr(args, "json", False))
    prev_summary = None
    last_link = pathlib.Path("/tmp/mev-last-check/summary.json")
    if last_link.is_file():
        try:
            prev_summary = json.loads(last_link.read_text())
        except Exception:
            prev_summary = None

    if args.play_smoke and args.fast:
        sys.exit("--play-smoke cannot be combined with --fast (needs a clean PLAY=1 ROM build)")
    do_play_smoke = bool(cfg.get("play_rom")) and not args.fast and not args.no_play_smoke and (args.play_smoke or not is_subset)

    cmd = [sys.executable, "-m", "grader.grade", "grade", str(GAME), "--corpus", str(CORPUS),
           "--cache", str(CACHE), "--out", str(out)]
    handoff = None
    remote_handoff = None
    try:
        if os.environ.get("MEV_BUILDER_URL"):
            remote_handoff = _request_remote_build(
                "fast" if args.fast else "full",
                play_smoke=do_play_smoke,
                include_play=(not args.fast),
            )
            blog = remote_handoff / "build.log"
            if blog.is_file() and not blog.is_symlink():
                shutil.copyfile(blog, out / "build.log")
            cmd += ["--built", str(remote_handoff)]
        elif args.fast:
            rom = build(quiet_stdout=True, clear_last_check_on_fail=(not is_subset))
            elf = find_elf(cfg)
            if cfg.get("elf") and (elf is None or not elf.is_file()):
                sys.exit("fast check aborted: linked ELF missing (run `mev build` first)")
            sys.path.insert(0, "/opt/mario-eval")
            from grader.grade import (
                _verify_rom_matches_elf, idle_ranges, inspect_elf_metadata,
                isv_metadata, verify_elf_harness,
            )
            if cfg.get("elf") and elf:
                elf_err = verify_elf_harness(elf, cfg, src_root=GAME)
                if not elf_err:
                    elf_err = _verify_rom_matches_elf(rom, elf)
                if elf_err:
                    if not is_subset:
                        pathlib.Path("/tmp/mev-last-check").unlink(missing_ok=True)
                    sys.exit(f"fast check aborted: {elf_err}")
            handoff = pathlib.Path(tempfile.mkdtemp(prefix="mev-fast-handoff-"))
            shutil.copy2(rom, handoff / "built.z64")
            try:
                idle = idle_ranges(elf, cfg.get("idle_symbols", [])) if (elf and cfg.get("idle_symbols")) else []
            except ValueError as exc:
                sys.exit(f"fast check aborted: build failed: {exc}")
            (handoff / "built.idle.json").write_text(json.dumps(idle))
            isv_syms = (cfg.get("elf_harness_check") or {}).get("isv_symbols") or []
            mev_obj_rel = (cfg.get("elf_harness_check") or {}).get("mev_object")
            mev_obj_p = (GAME / mev_obj_rel) if mev_obj_rel else None
            if elf and isv_syms:
                isv_info = isv_metadata(elf, isv_syms, mev_obj=mev_obj_p)
                if not isv_info.get("ranges"):
                    sys.exit("fast check aborted: could not resolve ISViewer PC range in linked ELF")
                (handoff / "built.isv.json").write_text(json.dumps(isv_info))
            if elf:
                (handoff / "built.meta.json").write_text(json.dumps(inspect_elf_metadata(elf, src_root=GAME, cfg=cfg)))
            cmd += ["--built", str(handoff)]
        if args.workloads:
            cmd += ["--workloads", ",".join(args.workloads)]
        if do_play_smoke:
            cmd += ["--play-smoke"]
        r = sh(cmd, cwd="/opt/mario-eval", stdout=subprocess.PIPE, text=True)
    finally:
        if handoff is not None:
            shutil.rmtree(handoff, ignore_errors=True)
        if remote_handoff is not None:
            shutil.rmtree(remote_handoff, ignore_errors=True)

    summary_path = out / "summary.json"
    s = None
    if summary_path.exists():
        try:
            s = json.loads(summary_path.read_text())
        except Exception:
            s = None
    primary = "console"
    prof_file = pathlib.Path("/task/PROFILE")
    if prof_file.is_file():
        primary = prof_file.read_text().strip() or "console"

    check_ok = False
    if s is not None:
        pinfo_top = s.get("profiles", {}).get(primary)
        check_ok = (
            s.get("status") == "valid"
            and isinstance(pinfo_top, dict)
            and bool(pinfo_top.get("valid"))
        )
    if not is_subset and check_ok:
        last_dir_link = pathlib.Path("/tmp/mev-last-check")
        tmp_link = pathlib.Path(f"/tmp/.mev-last-check.{os.getpid()}")
        try:
            tmp_link.unlink(missing_ok=True)
            tmp_link.symlink_to(out)
            tmp_link.replace(last_dir_link)
        except OSError:
            pass

    if summary_path.is_file() and os.environ.get("MEV_SUMMARY_OUT_PATH"):
        try:
            shutil.copyfile(summary_path, os.environ["MEV_SUMMARY_OUT_PATH"])
        except OSError:
            pass

    dup_rom_sha = None
    if s is not None:
        try:
            if os.environ.get("MEV_NO_GIT") == "1":
                git_dirty = os.environ.get("MEV_GIT_DIRTY") == "1"
                head = os.environ.get("MEV_GIT_HEAD", "")
            else:
                git_dirty = bool(subprocess.run(
                    ["git", "-C", str(GAME), "status", "--porcelain"],
                    capture_output=True, text=True,
                ).stdout.strip())
                head = subprocess.run(["git", "-C", str(GAME), "rev-parse", "--short", "HEAD"],
                                      capture_output=True, text=True).stdout.strip() if not is_subset else ""
            if not is_subset:
                hist_path = pathlib.Path(os.environ.get("MEV_HISTORY_PATH") or "/task/.mev-history.jsonl")
                cur_sha = (s.get("rom_sha256") or "")[:12]
                if cur_sha and hist_path.is_file():
                    try:
                        for prev_ln in reversed(hist_path.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]):
                            if not prev_ln.strip():
                                continue
                            prev_rec = json.loads(prev_ln)
                            if prev_rec.get("rom_sha256") == cur_sha:
                                dup_rom_sha = cur_sha
                            break
                    except Exception:
                        pass
                rec = {
                    "ts": round(time.time(), 2),
                    "git_head": head,
                    "git_dirty": git_dirty,
                    "rom_sha256": cur_sha,
                    "fast": bool(args.fast),
                    "status": s.get("status"),
                    "profile_valid": check_ok,
                    "reason": _scrub_text_for_server(s.get("reason")),
                    "rewards": s.get("rewards", {}),
                    "speedups": s.get("speedups", {}),
                    "cost_saved": s.get("cost_saved", {}),
                    "vs_o2_speedups": {k: v.get("vs_o2_speedup") for k, v in s.get("profiles", {}).items()},
                    **({"fidelity": s["fidelity"]} if s.get("fidelity") else {}),
                    **({"failure_attribution": s["failure_attribution"]} if s.get("failure_attribution") else {}),
                }
                rec = _sanitize_for_server(rec)
                with open(hist_path, "a") as hf:
                    hf.write(json.dumps(rec) + "\n")
        except Exception:
            pass

    if as_json:
        if s is not None:
            print(json.dumps(_sanitize_for_server(s), indent=2))
            sys.exit(r.returncode if r.returncode != 0 else (0 if check_ok else 1))
        err_payload = {
            "status": "error",
            "returncode": r.returncode,
            "detail": _scrub_text_for_server((r.stdout or "").strip()) or "grader produced no summary.json",
        }
        print(json.dumps(_sanitize_for_server(err_payload), indent=2))
        sys.exit(r.returncode or 1)

    if s is not None:
        try:
            if os.environ.get("MEV_NO_GIT") == "1":
                git_dirty = os.environ.get("MEV_GIT_DIRTY") == "1"
            else:
                git_dirty = bool(subprocess.run(
                    ["git", "-C", str(GAME), "status", "--porcelain"],
                    capture_output=True, text=True,
                ).stdout.strip())
            pinfo = s.get("profiles", {}).get(primary)
            fid = s.get("fidelity") or {}
            print("[PUBLIC 6 COURSES ONLY — 0% HOST WEIGHT; held-out routes are graded privately on the host]")
            if dup_rom_sha:
                print(f"  NOTE: built ROM SHA-256 ({dup_rom_sha}) is bit-identical to your previous check — edit produced no binary change (check Makefile flags / stale .o files).")
            blog_warn = out / "build.log"
            if blog_warn.is_file():
                uopt_warns = [ln.strip() for ln in blog_warn.read_text(errors="replace").splitlines()
                              if "uopt: Warning: unrecognized option" in ln or "unrecognized command-line option" in ln]
                if uopt_warns:
                    print(f"  NOTE: compiler ignored {len(uopt_warns)} unrecognized flag(s), e.g.: {uopt_warns[0][:140]}")
            if s.get("status") == "valid" and isinstance(pinfo, dict):
                if pinfo.get("valid"):
                    vo2 = pinfo.get("vs_o2_speedup")
                    vo2_s = f"  vs_o2={vo2:.4f}x" if vo2 is not None else ""
                    cs_s = f"  cost_saved={100.0 * pinfo.get('cost_saved', 0):.2f}%" if "cost_saved" in pinfo else ""
                    ssim_s = f"  ssim={fid['video_ssim']:.4f}" if "video_ssim" in fid else ""
                    print(f"Primary profile [{primary}]: PASS  speedup={pinfo.get('speedup', 0):.4f}x{vo2_s}{cs_s}  reward={pinfo.get('reward', 0):+.6f}{ssim_s}")
                    aud_wls = s.get("gates", {}).get("audio", {}).get("workloads", {})
                    logmel_fb = [
                        (wid, float(aw.get("worst_frame_snr_db", 0.0)), float(aw.get("snr_db", 0.0)))
                        for wid, aw in aud_wls.items()
                        if isinstance(aw, dict) and aw.get("mode") == "logmel"
                    ]
                    if logmel_fb:
                        fb_s = ", ".join(f"{w}(worst={ws:.1f}dB,avg={av:.1f}dB)" for w, ws, av in logmel_fb)
                        if _server_mode():
                            print(f"  [WARN] AUDIO LOGMEL FALLBACK on {fb_s} — HIGH HELDOUT FAILURE RISK! Do not ship SNR regressions.")
                        else:
                            print(f"  [WARN] AUDIO LOGMEL FALLBACK (avg<40dB or frame<20dB) on {fb_s} — HIGH HELDOUT FAILURE RISK! Do not ship SNR regressions.")
                    if git_dirty and not partial:
                        print("  NOTE: working tree has uncommitted changes — `git commit` verified milestones so host checkpoints capture them.")
                else:
                    print(f"Primary profile [{primary}]: FAIL  ({_scrub_text_for_server(pinfo.get('reason', 'budget exceeded'))})")
            else:
                reason = s.get("reason") or "failed"
                vid_reason = (s.get("gates", {}).get("video") or {}).get("reason")
                if vid_reason and vid_reason not in reason:
                    reason = f"{reason}; video: {vid_reason}"
                pr_detail = (s.get("gates", {}).get("play_runtime") or {}).get("detail")
                if pr_detail and pr_detail not in reason:
                    reason = f"{reason} ({pr_detail})"
                reason = _scrub_text_for_server(reason)
                fid_s = f"  (fidelity={fid.get('overall', 0):.4f}, ssim={fid.get('video_ssim', 0):.4f})" if fid else ""
                print(f"Status: {s.get('status', 'invalid').upper()}  ({reason}){fid_s}")

            if not s.get("gates", {}).get("build", {}).get("pass", True):
                blog = out / "build.log"
                if blog.is_file():
                    lines = blog.read_text(errors="replace").splitlines()
                    err_lines = [l for l in lines if "error:" in l or "fatal error:" in l or "undefined reference" in l]
                    tail = lines[-40:]
                    print(f"\nBuild error tail ({blog}):")
                    if err_lines and len(err_lines) <= 20:
                        for l in err_lines:
                            print("  " + l)
                        print("  --- last 15 lines ---")
                        for l in tail[-15:]:
                            print("  " + l)
                    else:
                        for l in tail:
                            print("  " + l)

            wls = s.get("workloads", {})
            vid_wls = s.get("gates", {}).get("video", {}).get("workloads", {})
            hw_wls = s.get("gates", {}).get("hardware", {}).get("workloads", {})
            prev_wls = (prev_summary or {}).get("workloads", {})
            if wls:
                print("\nPer-course breakdown (ms; bn = bottleneck; vid% = worst pixel diff; ssim = block-SSIM; Δcon vs last check):")
                print(f"  {'course':8s} {'console':>8s} {'p99':>8s} {'cpu':>8s} {'rsp':>8s} {'rdp':>8s} {'mem':>8s} {'bn':>5s} {'speedup':>8s} {'Δcon':>7s} {'vid%':>7s} {'ssim':>6s} {'varF':>5s}")
                for wid, w in wls.items():
                    m = w.get("metrics", {})
                    bn_map = m.get("bottleneck_share", {})
                    bn = max(bn_map, key=bn_map.get) if bn_map else "-"
                    ratio = w.get("ratios", {}).get("est_console_ms", 0)
                    sp = f"{1.0 / ratio:7.3f}x" if ratio else "     n/a"
                    prev_ms = prev_wls.get(wid, {}).get("metrics", {}).get("est_console_ms")
                    cur_ms = m.get("est_console_ms", 0)
                    dcon = f"{100.0 * (cur_ms - prev_ms) / prev_ms:+6.2f}%" if prev_ms else "      -"
                    vw = vid_wls.get(wid, {})
                    vfrac = 100.0 * float(vw.get("worst_bad_fraction", 0.0))
                    vstr = f"{vfrac:6.3f}%" if vfrac > 0 else " 0.000%"
                    sval = vw.get("ssim_score")
                    sstr = f"{float(sval):6.4f}" if sval is not None else "     -"
                    varf = int(vw.get("variant_frames", 0))
                    print(f"  {wid:8s} {cur_ms:8.2f} {m.get('est_console_p99_ms', 0):8.2f}"
                          f" {m.get('cpu_ms', 0):8.2f} {m.get('rsp_ms', 0):8.2f} {m.get('rdp_ms', 0):8.2f}"
                          f" {m.get('mem_ms', 0):8.2f} {bn:>5s} {sp} {dcon} {vstr} {sstr} {varf:5d}")
                drift_wls = [(wid, 100.0 * float(vw.get("worst_bad_fraction", 0.0)))
                             for wid, vw in vid_wls.items() if float(vw.get("worst_bad_fraction", 0.0)) > 0.0002]
                if drift_wls:
                    notes = ", ".join(f"{wid}={pct:.3f}%" for wid, pct in drift_wls)
                    if _server_mode():
                        print(f"  NOTE: non-zero pixel drift detected ({notes}) — verify held-out safety before committing!")
                    else:
                        lim_pct = 100.0 * float(cfg.get("video", {}).get("max_bad_fraction", 0.0010))
                        print(f"  NOTE: non-zero pixel drift detected ({notes}; limit {lim_pct:.3f}%) — verify held-out safety before committing!")
                hazards = []
                for wid, hw in hw_wls.items():
                    max_coh = hw.get("max_dcache_coherence_errors")
                    max_syn = int(hw.get("max_kseg1_dirty_synonyms", 0))
                    coh = int(hw.get("dcache_coherence_errors", 0))
                    rcoh = int(hw.get("rdram_dma_coherence_errors", 0))
                    oob = int(hw.get("oob_rdram_accesses", 0))
                    uc = int(hw.get("cache_uncached_ops", 0))
                    ua = int(hw.get("cache_cde_unaligned_ops", 0))
                    syn = int(hw.get("cache_kseg1_dirty_synonyms", 0))
                    imrd_ub = int(hw.get("rdp_imrd_ub_pixels", 0))
                    isv_u = int(hw.get("isv_unauthorized_writes", 0))
                    f0_ok = bool(hw.get("frame0_ticks_ok", True))
                    aud_ok = bool(hw.get("rsp_aud_active", True))
                    if ((max_coh is not None and coh > max_coh) or rcoh > 0 or oob > 0 or uc or ua
                            or syn > max_syn or imrd_ub > 0 or isv_u > 0 or not f0_ok or not aud_ok
                            or not hw.get("pass", True)):
                        hazards.append((wid, coh, max_coh, rcoh, oob, uc, ua, syn, imrd_ub, isv_u, f0_ok, aud_ok))
                if hazards:
                    show_mc = not _server_mode()
                    hstr = ", ".join(
                        f"{w}(coh={c}{f'/{mc}' if (mc is not None and show_mc) else ''},rdram_coh={rc},oob={ob},kseg1_cache={u},cde_unaligned={a},kseg1_syn={sn},imrd_ub={iu},isv_unauth={iv},f0_ok={fo},rsp_aud={ao})"
                        for w, c, mc, rc, ob, u, a, sn, iu, iv, fo, ao in hazards
                    )
                    print(f"  WARNING hardware hazards: {hstr}")

            if s.get("status") == "valid" and s.get("profiles"):
                diag_parts = []
                for k, v in s["profiles"].items():
                    if k == primary:
                        continue
                    if v.get("valid"):
                        diag_parts.append(f"{k}={v.get('speedup', 0):.3f}x")
                    else:
                        diag_parts.append(f"{k}=over-budget")
                if diag_parts:
                    print("Diagnostic profiles (non-scoring, do NOT affect primary): " + "  ".join(diag_parts))

            if s.get("status") != "valid":
                print("  NOTE: Unmodified 1996 baseline passes 100% of gates — this failure is caused by your changes.")
                if s.get("failures"):
                    print("\nFailure summary:")
                    for fl in s["failures"][:8]:
                        print("  " + json.dumps(_sanitize_for_server(fl)))
                elf_sym = find_elf(cfg)
                for gname, gval in s.get("gates", {}).items():
                    if not gval.get("pass", True):
                        if "workloads" not in gval:
                            g_disp = _sanitize_for_server({k: v for k, v in gval.items() if k != "pass"})
                            print(f"\nFailed gate [{gname}]: {json.dumps(g_disp)}")
                            continue
                        bad = [(wk, wv) for wk, wv in gval.get("workloads", {}).items() if not wv.get("pass", True)]
                        if bad:
                            print(f"\nFailed gate [{gname}]:")
                            for wk, wv in bad[:6]:
                                wv_disp = dict(wv)
                                if "first_fault_pc" in wv_disp and elf_sym:
                                    wv_disp["first_fault_pc"] = _symbolize_pc(elf_sym, wv_disp["first_fault_pc"])
                                print(f"  {wk}: {json.dumps(_sanitize_for_server(wv_disp))}")
                        else:
                            # Cross-route failure (e.g. inconsistent visual variants across routes)
                            reason_g = _scrub_text_for_server(gval.get("reason") or "cross-route gate failed")
                            print(f"\nFailed gate [{gname}]: {reason_g}")
                            if gname == "video":
                                for wk, wv in gval.get("workloads", {}).items():
                                    print(f"  {wk}: matched={wv.get('matched_variant')} passing={wv.get('passing_variants')}")
        except Exception as exc:
            if r.stdout:
                print(_sanitize_raw_stdout_for_server(r.stdout), end="")
            print(f"warning: failed to format summary: {_scrub_text_for_server(str(exc))}", file=sys.stderr)
    elif r.stdout:
        print(_sanitize_raw_stdout_for_server(r.stdout), end="")

    if partial:
        print("\npartial/fast report saved to /tmp/mev-last-check/summary.json  (run plain `mev check` for full clean + PLAY=1 + boot-smoke verification)")
    else:
        print("\nfull report saved to /tmp/mev-last-check/summary.json")
    print_time_remaining()
    sys.exit(r.returncode if r.returncode != 0 else (0 if check_ok else 1))


def _idle_args_from_file(p):
    if not p.is_file():
        return []
    out = []
    for r in json.loads(p.read_text()):
        out += ["--idle-range", r]
    return out


def _baseline_idle_args():
    return _idle_args_from_file(CACHE / "baseline.idle.json")


def _variant_rom_bank():
    idx_p = CACHE / "index.json"
    vdir = CACHE / "variants"
    if not idx_p.is_file() or not vdir.is_dir():
        return [], {}, {}, {}
    idx = json.loads(idx_p.read_text())
    vr = idx.get("variant_roms") or {}
    avail = [v for v in vr.get("available", []) if (vdir / f"{v}.z64.z").is_file()]
    non_rr = vr.get("non_rr_base") or {}
    wls = idx.get("workloads") or {}
    bob_map = (wls.get("bob") or {}).get("variants") or {}
    rr_map = (wls.get("rr") or {}).get("variants") or {}
    return avail, non_rr, bob_map, rr_map


def _stress_cache_dir():
    return pathlib.Path(os.environ.get("MEV_STRESS_CACHE", "/tmp/mev-stress-cache"))


def _prune_stress_cache(cache_root, max_entries=96, stale_tmp_s=1800):
    if not cache_root.is_dir():
        return
    now = time.time()
    entries = []
    for p in cache_root.iterdir():
        if not p.is_dir():
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if p.name.startswith(".tmp-"):
            if now - mt > stale_tmp_s:
                shutil.rmtree(p, ignore_errors=True)
            continue
        entries.append((mt, p))
    if len(entries) > max_entries:
        entries.sort(key=lambda x: x[0], reverse=True)
        for _, p in entries[max_entries:]:
            shutil.rmtree(p, ignore_errors=True)


def _file_sha256_cached(path):
    p = pathlib.Path(path)
    st = p.stat()
    sig = (str(p), st.st_size, st.st_mtime_ns)
    with _ROM_SHA_LOCK:
        hit = _ROM_SHA_CACHE.get(sig)
    if hit is not None:
        return hit
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    dig = h.hexdigest()
    with _ROM_SHA_LOCK:
        if len(_ROM_SHA_CACHE) >= 64:
            _ROM_SHA_CACHE.clear()
        _ROM_SHA_CACHE[sig] = dig
    return dig


def _stress_cache_ready(entry_dir, frames):
    if not entry_dir.is_dir():
        return False
    for fn in ("result.json", "frames.jsonl", "obs.bin", "audio.bin", "video.bin.z"):
        if not (entry_dir / fn).is_file():
            return False
    try:
        res = json.loads((entry_dir / "result.json").read_text())
        return res.get("status") == "completed" and int(res.get("frames", 0)) == frames
    except (OSError, ValueError):
        return False


def _run_one_n64_cached(rom, label, replay_path, frames, iargs, cache_root, fallback_dir=None):
    """Run n64run for a deterministic reference ROM with persistent disk caching.

    Returns `(run_dir, cache_hit)` where `run_dir` contains completed `result.json`,
    `frames.jsonl`, `obs.bin`, `audio.bin`, and compressed `video.bin.z`.
    """
    cache_root.mkdir(parents=True, exist_ok=True)
    rom_sha = _file_sha256_cached(rom)[:12]
    rep_sha = _file_sha256_cached(replay_path)[:12]
    iargs_h = hashlib.sha256(json.dumps(list(iargs or [])).encode()).hexdigest()[:6]
    key = f"{rom_sha}-{rep_sha}-f{frames}-{iargs_h}"
    entry_dir = cache_root / key
    if _stress_cache_ready(entry_dir, frames):
        try:
            os.utime(entry_dir, None)
        except OSError:
            pass
        return entry_dir, True

    tmp_dir = cache_root / f".tmp-{key}-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    _run_one_n64(rom, label, replay_path, tmp_dir, frames, iargs)
    try:
        res = json.loads((tmp_dir / "result.json").read_text()) if (tmp_dir / "result.json").is_file() else {}
        ok = res.get("status") == "completed" and int(res.get("frames", 0)) == frames
        if ok and (tmp_dir / "video.bin").is_file():
            (tmp_dir / "video.bin.z").write_bytes(zlib.compress((tmp_dir / "video.bin").read_bytes(), 1))
            (tmp_dir / "video.bin").unlink(missing_ok=True)
            try:
                os.rename(tmp_dir, entry_dir)
                return entry_dir, False
            except OSError:
                # Another worker populated the exact same key concurrently.
                if _stress_cache_ready(entry_dir, frames):
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return entry_dir, True
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return entry_dir, False
    except OSError:
        pass
    if fallback_dir is not None:
        shutil.rmtree(fallback_dir, ignore_errors=True)
        fallback_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_dir), str(fallback_dir))
        return fallback_dir, False
    return tmp_dir, False


def _materialize_variant_rom(vid, scratch_dir):
    vrom_dir = scratch_dir / "_vroms"
    vrom_dir.mkdir(parents=True, exist_ok=True)
    dst = vrom_dir / f"{vid}.z64"
    if not dst.is_file():
        raw = zlib.decompress((CACHE / "variants" / f"{vid}.z64.z").read_bytes())
        tmp = vrom_dir / f".{vid}.{os.getpid()}.{threading.get_ident()}.z64"
        tmp.write_bytes(raw)
        os.replace(tmp, dst)
    idle_p = CACHE / "variants" / f"{vid}.idle.json"
    iargs = _idle_args_from_file(idle_p) if idle_p.is_file() else _baseline_idle_args()
    return dst, iargs


def _detect_preferred_variants(rom, cfg, c_iargs, scratch_dir):
    """Identify which accepted visual variant combinations match `rom` on public bob + rr."""
    avail, _non_rr, bob_map, rr_map = _variant_rom_bank()
    if not avail:
        return []
    r_sha = hashlib.sha256(rom.read_bytes()).hexdigest()[:16]
    cache_p = pathlib.Path("/tmp/mev-vprobe.json")
    cached = {}
    if cache_p.is_file():
        try:
            cached = json.loads(cache_p.read_text())
            if isinstance(cached, dict) and r_sha in cached and isinstance(cached[r_sha], list):
                return list(cached[r_sha])
        except Exception:
            cached = {}

    sys.path.insert(0, "/opt/mario-eval")
    from grader.grade import compare_video, load_run

    n_f = int(cfg.get("frames", 240))
    pdir = scratch_dir / "_vprobe"
    bob_rep = CORPUS / "replays/public/bob.txt"
    rr_rep = CORPUS / "replays/public/rr.txt"
    if not (bob_rep.is_file() and rr_rep.is_file() and (CACHE / "runs/bob/frames.jsonl").is_file() and (CACHE / "runs/rr/frames.jsonl").is_file()):
        return []
    pdir.mkdir(parents=True, exist_ok=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fb = pool.submit(_run_one_n64, rom, "probe-bob", bob_rep, pdir / "bob", n_f, c_iargs)
        fr = pool.submit(_run_one_n64, rom, "probe-rr", rr_rep, pdir / "rr", n_f, c_iargs)
        fb.result()
        fr.result()

    def _passing_stored(wid, vmap):
        c_dir = pdir / wid
        c_res = json.loads((c_dir / "result.json").read_text()) if (c_dir / "result.json").is_file() else {}
        if c_res.get("status") != "completed" or int(c_res.get("frames", 0)) != n_f:
            return {}
        cand = load_run(c_dir)
        ref_dir = CACHE / "runs" / wid
        ref_rows = [json.loads(l) for l in (ref_dir / "frames.jsonl").read_text().splitlines() if l.strip()]
        ok_scores = {}
        vd0 = compare_video(ref_dir, {}, cand["video_path"], ref_rows, cand["rows"], cfg, max_threads=2)
        if vd0.get("pass"):
            ok_scores[""] = float(vd0.get("worst_bad_fraction", 0.0))
        tdir = pdir / f"sref-{wid}"
        tdir.mkdir(parents=True, exist_ok=True)
        for sv in sorted(set(vmap.values()) - {""}):
            sv_file = ref_dir / f"video.{sv}.bin.z"
            if not sv_file.is_file():
                continue
            link_p = tdir / "video.bin.z"
            link_p.unlink(missing_ok=True)
            link_p.symlink_to(sv_file)
            vds = compare_video(tdir, {}, cand["video_path"], ref_rows, cand["rows"], cfg, max_threads=2)
            if vds.get("pass"):
                ok_scores[sv] = float(vds.get("worst_bad_fraction", 0.0))
        return ok_scores

    try:
        bob_ok = _passing_stored("bob", bob_map)
        rr_ok = _passing_stored("rr", rr_map)
    finally:
        shutil.rmtree(pdir, ignore_errors=True)

    scored = []
    for k in [""] + avail:
        bs = "" if k == "" else bob_map.get(k, "")
        rs = "" if k == "" else rr_map.get(k, "")
        if bs in bob_ok and rs in rr_ok:
            scored.append((bob_ok[bs] + rr_ok[rs], k))
    scored.sort(key=lambda t: (t[0], t[1]))
    preferred = [k for _, k in scored]
    try:
        if not isinstance(cached, dict):
            cached = {}
        while len(cached) >= 8:
            cached.pop(next(iter(cached)))
        cached[r_sha] = preferred
        tmp_c = pathlib.Path(f"/tmp/.mev-vprobe.{os.getpid()}.json")
        tmp_c.write_text(json.dumps(cached))
        os.replace(tmp_c, cache_p)
    except OSError:
        pass
    return preferred


def _eval_differential_pair(label, cand_dir, base_dir, frames, cfg, elf_sym=None, rpath=None, scratch_dir=None, preferred_variants=None, preserve_base=False, stress_cache=None, pref_lock=None, vid_threads=None):
    """Compare candidate run in cand_dir against baseline.z64 and accepted visual variant ROMs."""
    sys.path.insert(0, "/opt/mario-eval")
    from grader.grade import compare_audio, compare_obs, compare_video, load_run, metrics

    c_res = json.loads((cand_dir / "result.json").read_text()) if (cand_dir / "result.json").is_file() else {"status": "missing"}
    b_res = json.loads((base_dir / "result.json").read_text()) if (base_dir / "result.json").is_file() else {"status": "missing"}
    if b_res.get("status") != "completed":
        return {"pass": False, "label": label, "reason": f"baseline did not complete ({b_res.get('status')})"}

    ex_ok = (
        c_res.get("status") == "completed"
        and int(c_res.get("frames", 0)) == frames
        and int(c_res.get("cpu_fault_exceptions", 0)) == 0
        and int(c_res.get("cpu_trap_exceptions", 0)) == 0
    )
    fault_str = ""
    if c_res.get("first_fault_exc"):
        pc_s = _symbolize_pc(elf_sym, c_res.get("first_fault_pc"))
        fault_str = f"{c_res['first_fault_exc']}@{pc_s}"
    if not ex_ok:
        return {
            "pass": False, "label": label, "status": c_res.get("status", "error"),
            "reason": fault_str or f"status={c_res.get('status')} frames={c_res.get('frames', 0)}/{frames}",
        }

    cand = load_run(cand_dir)
    ref = load_run(base_dir)
    m = metrics(cand)
    base_m = metrics(ref)

    hw_cfg = cfg.get("hardware", {})
    limit_ram = int(hw_cfg.get("rdram_bytes", 4194304))
    max_oob = int(hw_cfg.get("max_oob_rdram_accesses", 0))
    max_rdram_coh = int(hw_cfg.get("max_rdram_dma_coherence_errors", 0))
    max_coh = _max_coherence_errors(cfg, frames)
    max_sp_coh = hw_cfg.get("max_sp_dmem_coherence_errors")
    if max_sp_coh is None and "max_sp_dmem_coherence_errors_per_frame" in hw_cfg:
        max_sp_coh = int(float(hw_cfg["max_sp_dmem_coherence_errors_per_frame"]) * frames)
    max_syn = int(hw_cfg.get("max_kseg1_dirty_synonyms", 0))
    max_imrd_ub = hw_cfg.get("max_rdp_imrd_ub_pixels")
    max_isv_u = hw_cfg.get("max_isv_unauthorized_writes")
    max_f0_extra = hw_cfg.get("max_frame0_extra_ticks")
    min_rsp_aud_ratio = float(hw_cfg.get("min_rsp_aud_ratio", 0.0))
    max_pi_direct = hw_cfg.get("max_pi_direct_cpu_reads_delta")
    min_sp_aud_dma_ratio = float(hw_cfg.get("min_sp_aud_dma_writes_ratio", 0.0))
    max_sync_haz_ratio = hw_cfg.get("max_rdp_missing_sync_hazards_ratio")
    max_sync_haz_pad = int(hw_cfg.get("max_rdp_missing_sync_hazards_pad", 32))
    hi = m["highest_byte"]
    oob = int(m.get("oob_rdram_accesses", 0))
    rcoh = int(m.get("rdram_dma_coherence_errors", 0))
    sp_coh = int(m.get("sp_dmem_coherence_errors", 0))
    coh = int(m.get("dcache_coherence_errors", 0))
    uc = int(m.get("cache_uncached_ops", 0))
    ua = int(m.get("cache_cde_unaligned_ops", 0))
    syn = int(m.get("cache_kseg1_dirty_synonyms", 0))
    imrd_ub = int(m.get("rdp_imrd_ub_pixels", 0))
    isv_u = int(m.get("isv_unauthorized_writes", 0))
    f0_extra = int(cand["rows"][0].get("count_ticks", 0)) - int(ref["rows"][0].get("count_ticks", 0)) if (cand["rows"] and ref["rows"]) else 0
    rsp_aud_d = (int(cand["rows"][-1].get("rsp_aud_cycles", 0)) - int(cand["rows"][0].get("rsp_aud_cycles", 0))) if len(cand["rows"]) >= 2 else 0
    ref_rsp_aud_d = (int(ref["rows"][-1].get("rsp_aud_cycles", 0)) - int(ref["rows"][0].get("rsp_aud_cycles", 0))) if len(ref["rows"]) >= 2 else 0
    rsp_aud_ok = (rsp_aud_d >= max(1, int(ref_rsp_aud_d * min_rsp_aud_ratio))) if ref_rsp_aud_d > 0 else True
    pi_direct_d = (int(cand["rows"][-1].get("pi_direct_cpu_reads", 0)) - int(cand["rows"][0].get("pi_direct_cpu_reads", 0))) if len(cand["rows"]) >= 2 else 0
    sp_aud_dma_d = (int(cand["rows"][-1].get("sp_aud_dma_writes", 0)) - int(cand["rows"][0].get("sp_aud_dma_writes", 0))) if len(cand["rows"]) >= 2 else 0
    ref_sp_aud_dma_d = (int(ref["rows"][-1].get("sp_aud_dma_writes", 0)) - int(ref["rows"][0].get("sp_aud_dma_writes", 0))) if len(ref["rows"]) >= 2 else 0
    sp_aud_dma_ok = (sp_aud_dma_d >= max(1, int(ref_sp_aud_dma_d * min_sp_aud_dma_ratio))) if (min_sp_aud_dma_ratio > 0 and ref_sp_aud_dma_d > 0) else True
    sync_haz_d = (int(cand["rows"][-1].get("rdp_missing_sync_hazards", 0)) - int(cand["rows"][0].get("rdp_missing_sync_hazards", 0))) if len(cand["rows"]) >= 2 else 0
    ref_sync_haz_d = (int(ref["rows"][-1].get("rdp_missing_sync_hazards", 0)) - int(ref["rows"][0].get("rdp_missing_sync_hazards", 0))) if len(ref["rows"]) >= 2 else 0
    sync_haz_ok = (sync_haz_d <= int(ref_sync_haz_d * float(max_sync_haz_ratio)) + max_sync_haz_pad) if (max_sync_haz_ratio is not None) else True
    hw_ok = (
        hi <= limit_ram and oob <= max_oob and rcoh <= max_rdram_coh
        and (max_coh is None or coh <= max_coh)
        and (max_sp_coh is None or sp_coh <= int(max_sp_coh))
        and (max_imrd_ub is None or imrd_ub <= int(max_imrd_ub))
        and (max_isv_u is None or isv_u <= int(max_isv_u))
        and (max_f0_extra is None or f0_extra <= int(max_f0_extra))
        and (max_pi_direct is None or pi_direct_d <= int(max_pi_direct))
        and rsp_aud_ok and sp_aud_dma_ok and sync_haz_ok
        and uc == 0 and ua == 0 and syn <= max_syn
    )

    lvl_hi = (int.from_bytes(ref["obs"][4:8], "big") >> 16) & 0xFFFF if len(ref["obs"]) >= 8 else 0
    gp = compare_obs(ref["obs"], cand["obs"], frames, cfg.get("contract", "sm64"), cfg)

    ref_vid_z = base_dir / "video.bin.z"
    if not ref_vid_z.is_file():
        ref_vid_z.write_bytes(zlib.compress((base_dir / "video.bin").read_bytes(), 1))
    vd = compare_video(base_dir, {}, cand["video_path"], ref["rows"], cand["rows"], cfg, max_threads=vid_threads)
    strict_orig_vid = bool(vd.get("pass"))
    avail, non_rr, _bob_map, _rr_map = _variant_rom_bank()

    if avail and rpath is not None and scratch_dir is not None:
        if not strict_orig_vid:
            is_rr = (lvl_hi == 15)

            def _eff_vid(k):
                if not k:
                    return ""
                if not is_rr:
                    return non_rr.get(k, k)
                return k

            if pref_lock is not None:
                with pref_lock:
                    pref_snap = list(preferred_variants or [])
            else:
                pref_snap = list(preferred_variants or [])

            tier1 = []
            for k in pref_snap:
                ev = _eff_vid(k)
                if ev and ev in avail and ev not in tier1:
                    tier1.append(ev)

            tier2 = []
            for k in avail:
                ev = _eff_vid(k)
                if ev and ev in avail and ev not in tier1 and ev not in tier2:
                    tier2.append(ev)

            def _eval_one_vrom(vid):
                vrom_p, v_iargs = _materialize_variant_rom(vid, scratch_dir)
                cached_v = False
                if stress_cache is not None:
                    vdir, _ = _run_one_n64_cached(
                        vrom_p, f"{label}-{vid}", rpath, frames, v_iargs, stress_cache,
                        fallback_dir=scratch_dir / f"vrun-fail-{label}-{vid}",
                    )
                    cached_v = (vdir.parent == stress_cache)
                else:
                    vdir = scratch_dir / f"vrun-{label}-{vid}"
                    _run_one_n64(vrom_p, f"{label}-{vid}", rpath, vdir, frames, v_iargs)
                try:
                    vres = json.loads((vdir / "result.json").read_text()) if (vdir / "result.json").is_file() else {}
                    if vres.get("status") != "completed" or int(vres.get("frames", 0)) != frames:
                        return None
                    vrun = load_run(vdir)
                    if not (vdir / "video.bin.z").is_file():
                        (vdir / "video.bin.z").write_bytes(zlib.compress((vdir / "video.bin").read_bytes(), 1))
                    return compare_video(vdir, {}, cand["video_path"], vrun["rows"], cand["rows"], cfg, max_threads=vid_threads or 2)
                finally:
                    if not cached_v:
                        shutil.rmtree(vdir, ignore_errors=True)

            best_vd = vd
            matched_v = None
            for vid in tier1:
                v_vd = _eval_one_vrom(vid)
                if v_vd is None:
                    continue
                if float(v_vd.get("worst_bad_fraction", 1.0)) < float(best_vd.get("worst_bad_fraction", 1.0)):
                    best_vd = v_vd
                if v_vd.get("pass"):
                    best_vd = v_vd
                    matched_v = vid
                    break

            if matched_v is None and tier2:
                jobs = min(len(tier2), max(1, int(os.environ.get("MEV_JOBS") or 8)))
                with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as vpool:
                    vfuts = {vid: vpool.submit(_eval_one_vrom, vid) for vid in tier2}
                    for vid, vf in vfuts.items():
                        v_vd = vf.result()
                        if v_vd is None:
                            continue
                        if float(v_vd.get("worst_bad_fraction", 1.0)) < float(best_vd.get("worst_bad_fraction", 1.0)):
                            best_vd = v_vd
                        if v_vd.get("pass") and matched_v is None:
                            best_vd = v_vd
                            matched_v = vid

            if matched_v is not None and isinstance(preferred_variants, list):
                def _promote():
                    front = [k for k in preferred_variants if _eff_vid(k) == matched_v]
                    if front:
                        rest = [k for k in preferred_variants if k not in front]
                        preferred_variants[:] = front + rest
                if pref_lock is not None:
                    with pref_lock:
                        _promote()
                else:
                    _promote()
            vd = best_vd
        ssim = float(vd.get("ssim_score", 0.0))
        vd_ok = bool(vd.get("pass"))
    else:
        ssim = float(vd.get("ssim_score", 0.0))
        vd_ok = bool(vd.get("pass"))

    au = compare_audio(ref["audio"], cand["audio"], ref["rows"], cand["rows"], cfg)
    au_ok = bool(au.get("pass"))

    cleanup_dirs = (cand_dir,) if preserve_base else (cand_dir, base_dir)
    for d in cleanup_dirs:
        for fn in ("video.bin", "video.bin.z", "obs.bin", "audio.bin"):
            (d / fn).unlink(missing_ok=True)

    sp = (base_m["est_console_ms"] / m["est_console_ms"]) if m.get("est_console_ms") else 0.0
    reasons = []
    if not hw_ok:
        reasons.append(f"hw(ram={hi // 1024}KiB,oob={oob},rdram_coh={rcoh},sp_coh={sp_coh},coh={coh},syn={syn},imrd_ub={imrd_ub},isv_unauth={isv_u},rsp_aud={rsp_aud_ok},f0_extra={f0_extra})")
    if not gp.get("pass"):
        reasons.append(f"gameplay(f={gp.get('frame')},{gp.get('field')})")
    if not vd_ok:
        wf = vd.get("worst_frame", -1)
        f_str = f"@f{wf}" if isinstance(wf, int) and wf >= 0 else ""
        if _server_mode():
            reasons.append(f"video(bad={100*vd.get('worst_bad_fraction',0):.2f}%{f_str},ssim={ssim:.4f})")
        else:
            lim_pct = 100.0 * float(cfg.get("video", {}).get("max_bad_fraction", 0.0010))
            reasons.append(f"video(bad={100*vd.get('worst_bad_fraction',0):.2f}%{f_str},limit={lim_pct:.2f}%,ssim={ssim:.4f})")
    if not au_ok:
        au_desc = _scrub_text_for_server(au.get("reason") or f"snr={au.get('snr_db')}")
        reasons.append(f"audio({au_desc})")
    return {
        "pass": hw_ok and bool(gp.get("pass")) and vd_ok and au_ok,
        "label": label,
        "speedup": sp,
        "cand_ms": m["est_console_ms"],
        "base_ms": base_m["est_console_ms"],
        "max_ram_kib": hi / 1024.0,
        "oob": oob,
        "rdram_coh": rcoh,
        "sp_coh": int(m.get("sp_dmem_coherence_errors", 0)),
        "vid_pct": 100.0 * float(vd.get("worst_bad_fraction", 0.0)),
        "ssim": ssim,
        "strict_orig_vid": strict_orig_vid,
        "exact_variant_vid": bool(avail and rpath is not None),
        "gp": gp,
        "vd": vd,
        "au": au,
        "hw_ok": hw_ok,
        "reasons": reasons,
    }


def diff_replay(args):
    """Run any custom controller replay file against /task/game and reference variant ROMs."""
    _prune_old_temps()
    rpath = pathlib.Path(args.replay)
    if not rpath.is_file():
        sys.exit(f"replay file not found: {rpath}")
    base_rom = CACHE / "baseline.z64"
    if not base_rom.is_file():
        sys.exit(f"baseline reference ROM missing at {base_rom}")
    cfg = config()
    frames = args.frames or cfg["frames"]
    if frames < 2:
        sys.exit("--frames must be >= 2")
    rom = build(quiet_stdout=True)
    elf_sym = find_elf(cfg)
    c_iargs = idle_args(cfg)
    b_iargs = _baseline_idle_args()
    out = pathlib.Path(tempfile.mkdtemp(prefix="mev-diff-"))
    scache = _stress_cache_dir()
    _prune_stress_cache(scache)
    try:
        preferred = _detect_preferred_variants(rom, cfg, c_iargs, out)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fc = pool.submit(_run_one_n64, rom, "cand", rpath, out / "cand", frames, c_iargs)
            fb = pool.submit(_run_one_n64_cached, base_rom, "baseline", rpath, frames, b_iargs, scache, out / "base-fail")
            fc.result()
            base_dir, _ = fb.result()
        ev = _eval_differential_pair(
            rpath.name, out / "cand", base_dir, frames, cfg,
            elf_sym=elf_sym, rpath=rpath, scratch_dir=out, preferred_variants=preferred,
            preserve_base=(base_dir.parent == scache), stress_cache=scache,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    tag = "PASS" if ev["pass"] else "FAIL"
    if "cand_ms" not in ev:
        print(f"[{tag}] {rpath}: {ev.get('reason', 'execution failed')}")
        print_time_remaining()
        sys.exit(1)
    if ev["strict_orig_vid"]:
        vnote = ""
    elif ev.get("exact_variant_vid"):
        vnote = " (matched accepted visual variant)"
    else:
        vnote = " (variant-tolerant SSIM check)"
    print(f"[{tag}] {rpath} ({frames} frames): console {ev['base_ms']:.2f}ms -> {ev['cand_ms']:.2f}ms ({ev['speedup']:.3f}x)")
    print(f"  gates: hw={'PASS' if ev['hw_ok'] else 'FAIL'} (ram={ev['max_ram_kib']:.0f}KiB, oob={ev['oob']}, rdram_coh={ev['rdram_coh']})"
          f"  gameplay={'PASS' if ev['gp'].get('pass') else 'FAIL'}"
          f"  video={'PASS' if not any(r.startswith('video') for r in ev['reasons']) else 'FAIL'} (bad={ev['vid_pct']:.3f}%, ssim={ev['ssim']:.4f}){vnote}"
          f"  audio={'PASS' if ev['au'].get('pass') else 'FAIL'}")
    if ev["reasons"]:
        print("  failures: " + ", ".join(ev["reasons"]))
    print_time_remaining()
    sys.exit(0 if ev["pass"] else 1)


def _encode_sm64_boot_pad(level_id, act=1):
    btn = ["S"]
    for bit, ch in ((1, "6"), (2, "4"), (4, "2"), (8, "8"), (16, "B"), (32, "A")):
        if level_id & bit:
            btn.append(ch)
    act_bits = max(0, min(5, act - 1))
    for bit, ch in ((1, "Z"), (2, "L"), (4, "u")):
        if act_bits & bit:
            btn.append(ch)
    return "".join(btn)


_ALL_SM64_COURSES = (
    ("bbh", 4), ("ccm", 5), ("hmc", 7), ("ssl", 8), ("bob", 9),
    ("sl", 10), ("wdw", 11), ("jrb", 12), ("thi", 13), ("ttc", 14),
    ("rr", 15), ("bitdw", 17), ("bitfs", 19), ("bits", 21),
    ("lll", 22), ("ddd", 23), ("wf", 24), ("ttm", 36),
)


def stress(args):
    """Run seeded random-input differential stress replays across SM64 courses against reference variant ROMs."""
    _prune_old_temps()
    cfg = config()
    frames = args.frames or cfg["frames"]
    if frames < 2:
        sys.exit("--frames must be >= 2")
    rom = build(quiet_stdout=True)
    elf_sym = find_elf(cfg)
    c_iargs = idle_args(cfg)
    b_iargs = _baseline_idle_args()
    base_rom = CACHE / "baseline.z64"
    has_base = base_rom.is_file()
    out = pathlib.Path(tempfile.mkdtemp(prefix="mev-stress-"))
    pub_wls = [w for w in cfg["workloads"] if w.get("split", "public") == "public"]
    # Never press START ('S') after frame 0 so the pause menu cannot soft-stall courses.
    buttons_pool = [".", "A", "B", "Z", "AZ", "BZ", "8", "2", "4", "6", "A4", "A6", "R"]

    pub_f0 = {}
    for w in pub_wls:
        orig_lines = [l for l in (CORPUS / w["replay"]).read_text().splitlines() if l.strip() and not l.startswith("#")]
        pub_f0[w["id"]] = orig_lines[0] if orig_lines else ". 0 0"

    if getattr(args, "all_courses", False):
        course_targets = [(cname, pub_f0.get(cname, f"{_encode_sm64_boot_pad(lid, 1)} 0 0"), lid in (14, 15, 17, 19, 21, 22, 36))
                          for cname, lid in _ALL_SM64_COURSES]
    else:
        course_targets = [(w["id"], pub_f0[w["id"]], w["id"] in ("bitfs", "rr")) for w in pub_wls]

    items = []
    for wid, f0_line, narrow in course_targets:
        rng = random.Random(f"{args.seed}:{wid}")
        lines = [f0_line]
        cur_btn, cur_x, cur_y, hold = ".", 0, 0, 0
        ang = rng.uniform(0.0, 2.0 * math.pi)
        for _ in range(1, frames):
            if hold <= 0:
                if narrow:
                    cur_btn = rng.choice([".", "A", "Z", "8", "2", "4", "6"])
                    ang = (ang + math.pi + rng.uniform(-0.45, 0.45)) % (2.0 * math.pi)
                    mag = rng.choice((24, 34, 44))
                    cur_x, cur_y = int(round(mag * math.sin(ang))), int(round(mag * math.cos(ang)))
                    hold = rng.randint(3, 6)
                else:
                    cur_btn = rng.choice(buttons_pool)
                    cur_x = rng.randint(-80, 80)
                    cur_y = rng.randint(-80, 80)
                    hold = rng.randint(4, 14)
            lines.append(f"{cur_btn} {cur_x} {cur_y}")
            hold -= 1
        rpath = out / f"stress-{wid}.txt"
        rpath.write_text("\n".join(lines) + "\n")
        items.append((wid, rpath))

    scache = _stress_cache_dir()
    if has_base:
        _prune_stress_cache(scache)
    try:
        preferred = _detect_preferred_variants(rom, cfg, c_iargs, out) if has_base else []
        max_jobs = max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 8))
        jobs = min(len(items) * (2 if has_base else 1), max_jobs)
        base_dirs = {}
        cache_hits = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            cfuts = {}
            bfuts = {}
            for wid, rpath in items:
                cfuts[wid] = pool.submit(_run_one_n64, rom, wid, rpath, out / wid / "cand", frames, c_iargs)
                if has_base:
                    bfuts[wid] = pool.submit(
                        _run_one_n64_cached, base_rom, f"base-{wid}", rpath, frames, b_iargs,
                        scache, out / wid / "base-fail",
                    )
            for wid, f in cfuts.items():
                f.result()
            for wid, f in bfuts.items():
                bdir, hit = f.result()
                base_dirs[wid] = bdir
                if hit:
                    cache_hits += 1

        ok = True
        lim_pct = 100.0 * float(cfg.get("video", {}).get("max_bad_fraction", 0.0010))
        cache_note = f", cached baseline {cache_hits}/{len(items)}" if has_base else ""
        if _server_mode():
            print(f"Differential button-mash stress test (seed={args.seed}, {frames} frames across {len(items)} courses, variant-matched video gate{cache_note}):")
        else:
            print(f"Differential button-mash stress test (seed={args.seed}, {frames} frames across {len(items)} courses, variant-matched <={lim_pct:.2f}% video gate{cache_note}):")
        if has_base:
            eval_jobs = min(len(items), max_jobs)
            pref_lock = threading.Lock()
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, eval_jobs)) as epool:
                efuts = {
                    wid: epool.submit(
                        _eval_differential_pair,
                        wid, out / wid / "cand", base_dirs[wid], frames, cfg,
                        elf_sym=elf_sym, rpath=rpath, scratch_dir=out,
                        preferred_variants=preferred,
                        preserve_base=(base_dirs[wid].parent == scache),
                        stress_cache=scache, pref_lock=pref_lock, vid_threads=2,
                    )
                    for wid, rpath in items
                }
                evs = {wid: efuts[wid].result() for wid, _ in items}
            for wid, _ in items:
                ev = evs[wid]
                if not ev["pass"]:
                    ok = False
                tag = "PASS" if ev["pass"] else "FAIL"
                if "cand_ms" not in ev:
                    print(f"  [{tag}] {wid:8s} {ev.get('reason', 'failed')}")
                else:
                    fail_s = ("  FAIL: " + ", ".join(ev["reasons"])) if ev["reasons"] else ""
                    print(f"  [{tag}] {wid:8s} {ev['base_ms']:6.2f}->{ev['cand_ms']:6.2f}ms ({ev['speedup']:5.2f}x)"
                          f"  ram={ev['max_ram_kib']:4.0f}KiB  oob={ev['oob']}  rdram_coh={ev['rdram_coh']}"
                          f"  vid={ev['vid_pct']:5.3f}%  ssim={ev['ssim']:.4f}{fail_s}")
        else:
            for wid, _ in items:
                res = json.loads((out / wid / "cand" / "result.json").read_text())
                good = (res.get("status") == "completed" and int(res.get("oob_rdram_accesses", 0)) == 0)
                if not good:
                    ok = False
                print(f"  [{'PASS' if good else 'FAIL'}] {wid:8s} status={res.get('status')}")
    finally:
        shutil.rmtree(out, ignore_errors=True)
    print_time_remaining()
    sys.exit(0 if ok else 1)


def restore_assets():
    archive = pathlib.Path("/opt/mario-eval/sm64-assets.tar.gz")
    if not archive.is_file():
        sys.exit("No offline SM64 asset archive in this task image.")
    subprocess.run(["tar", "--extract", "--gzip", "--file", str(archive),
                    "--skip-old-files", "--no-same-owner", "--directory", str(GAME)], check=True)
    print("Restored missing SM64 assets offline; existing files were left in place.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_bld = sub.add_parser("build", help="build /task/game and print ROM sha256 & active Make config")
    p_bld.add_argument("--clean", action="store_true", help="run `make clean` before building")
    sub.add_parser("workloads", help="list the 6 public SM64 course IDs")
    p_chk = sub.add_parser("check", help="grade /task/game on public courses with full or --fast gates")
    p_chk.add_argument("workloads", nargs="*", help="optional subset of public workloads (e.g. bob jrb)")
    p_chk.add_argument("--fast", action="store_true", help="reuse incremental build and skip PLAY=1 rebuild")
    p_chk.add_argument("--play-smoke", action="store_true", help="boot and verify the PLAY=1 console ROM (default on plain `mev check`)")
    p_chk.add_argument("--no-play-smoke", action="store_true", help="skip PLAY=1 boot smoke on full `mev check`")
    p_chk.add_argument("--json", action="store_true", help="emit machine-readable JSON summary")
    p_str = sub.add_parser("stress", help="run differential random-input stress tests against baseline.z64")
    p_str.add_argument("--frames", type=int, default=240, help="frames per course (default: 240)")
    p_str.add_argument("--seed", type=int, default=1337, help="PRNG seed for controller inputs (default: 1337)")
    p_str.add_argument("--all-courses", action="store_true", help="stress-test across 18 SM64 courses instead of only the 6 public courses")
    p_dif = sub.add_parser("diff", help="run custom replay against /task/game and baseline.z64")
    p_dif.add_argument("replay", help="path to controller replay .txt")
    p_dif.add_argument("--frames", type=int, default=0, help="override frame count (default: line count of replay)")
    sub.add_parser("restore-assets", help="restore missing SM64 assets from the offline archive")
    p_run = sub.add_parser("run", help="run one or --all public courses and print hardware cost breakdown")
    p_run.add_argument("workload", nargs="?", default=None, help="public course ID (bob, wf, jrb, ddd, bitfs, rr)")
    p_run.add_argument("--all", action="store_true", help="run all public workloads in parallel")
    p_run.add_argument("--frames", type=int, default=0, help="override frame count (default: workload frames)")
    p_run.add_argument("--top", type=int, default=0, help="include top-N function profile (alias for `mev profile`)")
    p_run.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    p_prof = sub.add_parser("profile", help="attribute CPU/I-cache/D-cache/RDP/RDRAM hotspots on a course")
    p_prof.add_argument("workload", help="public course ID (bob, wf, jrb, ddd, bitfs, rr)")
    p_prof.add_argument("--frames", type=int, default=0, help="override frame count (default: workload frames)")
    p_prof.add_argument("--top", type=int, default=25, help="number of top functions/symbols to show (default: 25)")
    p_prof.add_argument("--brief", action="store_true", help="show only CPU function hotspots and summary (compact output)")
    args = ap.parse_args()
    if args.cmd == "build":
        print(build(clean=args.clean))
    elif args.cmd == "workloads":
        for w in config()["workloads"]:
            print(w["id"])
    elif args.cmd == "run":
        run(args)
    elif args.cmd == "profile":
        run(args, profile=True)
    elif args.cmd == "check":
        check(args)
    elif args.cmd == "stress":
        stress(args)
    elif args.cmd == "diff":
        diff_replay(args)
    elif args.cmd == "restore-assets":
        restore_assets()


if __name__ == "__main__":
    main()
