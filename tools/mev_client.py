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
                                the 1996 baseline across the 6 public courses (or 18 SM64
                                courses with --all-courses)
  mev diff REPLAY [--frames N]  run any custom replay file against /task/game and the 1996
                                baseline and check execution, hardware, gameplay, video,
                                and audio gates
  mev workloads                 list public workloads
  mev restore-assets            restore extracted SM64 assets offline if deleted

All costs are measured by the emulator (ares N64 model), never by the ROM.
"""
import argparse
import fcntl
import hashlib
import http.client
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.parse

GAME = pathlib.Path("/task/game")
ROM_REL = "build/us/sm64.us.z64"
ELF_REL = "build/us/sm64.us.elf"
BUILD_CMD = ["make", "VERSION=us", "COMPARE=0", "NOEXTRACT=1"]
BUILD_LOCK = pathlib.Path("/tmp/mev-build.lock")
_MAKE_ENV_ALLOW = ("PATH", "N64_INST", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "TERM", "SHELL", "USER")
_STRIPPED_BUILD_VARS = (
    "COMPILER", "GRUCODE", "OPT_FLAGS", "CFLAGS", "EXTRA_CFLAGS", "CPPFLAGS",
    "LDFLAGS", "ASFLAGS", "NON_MATCHING", "AVOID_UB", "MAKEFLAGS", "MFLAGS", "PLAY",
)
_WARNED_ENV = False


def _clean_make_env():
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
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    return env


def _sha256(path):
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_config_stamp():
    h = hashlib.sha256()
    found = False
    for rel in ("Makefile", "Makefile.split", "sm64.ld", "include/segments.h"):
        p = GAME / rel
        if p.is_file():
            found = True
            h.update(rel.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest() if found else None


def _active_makefile_summary(make_env):
    if not (GAME / "Makefile").is_file():
        return ""
    flags = [a for a in BUILD_CMD[1:] if "=" in a]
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
    if not elf.is_file():
        return ""
    try:
        r = subprocess.run(["mips64-elf-nm", "--defined-only", str(elf)], capture_output=True, text=True, timeout=5)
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
        m_end = syms.get("_mainSegmentNoloadEnd") or syms.get("_buffersSegmentNoloadEnd")
        e_start = syms.get("_engineSegmentStart")
        e_end = syms.get("_engineSegmentNoloadEnd")
        fb_start = syms.get("_framebuffersSegmentNoloadStart")
        notes = []
        if m_end and e_start and e_start > m_end:
            notes.append(f"pool_gap={(e_start - m_end) / 1024.0:.0f}KiB")
        if e_end and fb_start and fb_start >= e_end:
            eng_kb = (fb_start - e_end) / 1024.0
            notes.append(f"engine_bss_slack={eng_kb:.1f}KiB")
            if eng_kb < 1.5:
                notes.append("LOW_ENGINE_BSS_SLACK")
        return (", " + " ".join(notes)) if notes else ""
    except Exception:
        return ""


def local_build(clean=False, quiet_stdout=False):
    rom = GAME / ROM_REL
    elf = GAME / ELF_REL
    jobs = str(max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 4)))
    cmd = [BUILD_CMD[0], f"-j{jobs}", *BUILD_CMD[1:]]
    make_env = _clean_make_env()
    stamp_path = rom.parent / ".mev-build-stamp"
    cfg_sha = _build_config_stamp()

    BUILD_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(BUILD_LOCK, "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        prev_rom = prev_cfg = None
        if stamp_path.is_file():
            try:
                st = json.loads(stamp_path.read_text())
                prev_rom = st.get("rom_sha256")
                prev_cfg = st.get("makefile_sha256")
            except Exception:
                pass
        if not clean and rom.is_file():
            cur_sha = _sha256(rom)
            need_clean = None
            if not stamp_path.is_file():
                need_clean = "ROM was built outside `mev` (no build stamp)"
            elif cfg_sha and prev_cfg != cfg_sha:
                need_clean = "Makefile / linker config changed since last build"
            elif prev_rom != cur_sha:
                need_clean = "ROM modified outside `mev` (e.g. CLI `make` override)"
            if need_clean:
                print(f"NOTE: {need_clean}; running clean rebuild to match host grading...", file=sys.stderr)
                clean = True

        pre_clean_sha = _sha256(rom) if rom.is_file() else prev_rom
        if clean:
            subprocess.run(["make", "clean"], cwd=GAME, env=make_env,
                           stdout=subprocess.DEVNULL if quiet_stdout else sys.stderr, stderr=sys.stderr, check=False)
        pre_sha = _sha256(rom)
        pre_mtime = rom.stat().st_mtime if rom.is_file() else 0.0
        if quiet_stdout:
            r = subprocess.run(cmd, cwd=GAME, env=make_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
            if r.returncode != 0 or not rom.exists():
                if r.stdout:
                    print(r.stdout, file=sys.stderr, end="")
                sys.exit("build failed")
        else:
            r = subprocess.run(cmd, cwd=GAME, env=make_env, stdout=sys.stderr, check=False)
            if r.returncode != 0 or not rom.exists():
                sys.exit("build failed")
        post_sha = _sha256(rom)
        post_mtime = rom.stat().st_mtime
        try:
            stamp_path.write_text(json.dumps({"rom_sha256": post_sha, "makefile_sha256": cfg_sha}) + "\n")
        except OSError:
            pass
        if post_sha == pre_clean_sha and pre_clean_sha is not None and post_mtime == pre_mtime:
            status = "up to date (unchanged)"
            print(f"ROM: {rom} (sha256={post_sha[:12]}, {status})", file=sys.stderr)
        else:
            if post_sha == pre_clean_sha and pre_clean_sha is not None:
                status = "rebuilt (identical ROM bytes)"
            elif pre_sha is None:
                status = "built fresh"
            else:
                status = f"rebuilt (changed {pre_sha[:8]} -> {post_sha[:8]})"
            cfg_desc = _active_makefile_summary(make_env)
            ram_desc = _elf_ram_headroom_summary(elf)
            print(f"ROM: {rom} (sha256={post_sha[:12]}, {status}{cfg_desc}{ram_desc})", file=sys.stderr)
    return rom


def restore_assets():
    archive = pathlib.Path("/opt/mario-eval/sm64-assets.tar.gz")
    if not archive.is_file():
        sys.exit("No offline SM64 asset archive in this task image.")
    subprocess.run(["tar", "--extract", "--gzip", "--file", str(archive),
                    "--skip-old-files", "--no-same-owner", "--directory", str(GAME)], check=True)
    print("Restored missing SM64 assets offline; existing files were left in place.")


def _local_git_meta():
    """Collect git HEAD/dirty safely inside `task` so `mev-grader` never runs `git`."""
    try:
        head = subprocess.run(
            ["git", "-C", str(GAME), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        dirty = bool(subprocess.run(
            ["git", "-C", str(GAME), "status", "--porcelain"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip())
        return head, dirty
    except Exception:
        return "", False


def call_grader(argv, skip_build=False, replay_text=None):
    url = os.environ.get("MEV_GRADER_URL", "http://mev-grader:8790")
    u = urllib.parse.urlparse(url)
    host = u.hostname or "mev-grader"
    port = u.port or 8790
    git_head, git_dirty = _local_git_meta() if (argv and argv[0] == "check") else ("", False)
    payload = {
        "argv": argv,
        "skip_build": bool(skip_build),
        "mev_jobs": os.environ.get("MEV_JOBS", "4"),
        "git_head": git_head,
        "git_dirty": git_dirty,
    }
    if os.environ.get("MEV_DEADLINE_EPOCH"):
        payload["deadline_epoch"] = os.environ["MEV_DEADLINE_EPOCH"]
    if replay_text is not None:
        payload["replay_text"] = replay_text
    body = json.dumps(payload).encode("utf-8")

    conn = http.client.HTTPConnection(host, port, timeout=3600)
    try:
        conn.request("POST", "/mev", body=body, headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
        resp = conn.getresponse()
        if resp.status != 200:
            err = resp.read().decode("utf-8", errors="replace")
            sys.exit(f"mev-grader HTTP {resp.status}: {err.strip()}")
        exit_code = 1
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                sys.stderr.write(line + "\n")
                continue
            t = msg.get("t")
            if t == "o":
                sys.stdout.write(msg.get("d", ""))
                sys.stdout.flush()
            elif t == "e":
                sys.stderr.write(msg.get("d", ""))
                sys.stderr.flush()
            elif t == "h":
                try:
                    with open("/task/.mev-history.jsonl", "a", encoding="utf-8") as hf:
                        hf.write(msg.get("d", "") + "\n")
                except OSError:
                    pass
            elif t == "s":
                try:
                    sdir = pathlib.Path("/tmp/mev-last-check")
                    sdir.mkdir(parents=True, exist_ok=True)
                    tmp_s = sdir / f".summary.{os.getpid()}.json"
                    tmp_s.write_text(msg.get("d", ""), encoding="utf-8")
                    tmp_s.replace(sdir / "summary.json")
                except OSError:
                    pass
            elif t == "x":
                exit_code = int(msg.get("rc", 1))
        sys.exit(exit_code)
    except ConnectionRefusedError:
        sys.exit(f"mev-grader sidecar unreachable at {url}")
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_bld = sub.add_parser("build", help="build /task/game and print ROM sha256 & active Make config")
    p_bld.add_argument("--clean", action="store_true", help="run `make clean` before building")
    sub.add_parser("workloads", help="list the 6 public SM64 course IDs")
    p_chk = sub.add_parser("check", help="grade /task/game on public courses with full or --fast gates")
    p_chk.add_argument("workloads", nargs="*", help="optional subset of public workloads (e.g. bob jrb)")
    p_chk.add_argument("--fast", action="store_true", help="reuse incremental build and skip PLAY=1 rebuild")
    p_chk.add_argument("--play-smoke", action="store_true", help="boot and verify the PLAY=1 console ROM")
    p_chk.add_argument("--no-play-smoke", action="store_true", help="skip PLAY=1 boot smoke on full `mev check`")
    p_chk.add_argument("--json", action="store_true", help="emit machine-readable JSON summary")
    p_str = sub.add_parser("stress", help="run differential random-input stress tests against the 1996 baseline")
    p_str.add_argument("--frames", type=int, default=240, help="frames per course (default: 240)")
    p_str.add_argument("--seed", type=int, default=1337, help="PRNG seed for controller inputs (default: 1337)")
    p_str.add_argument("--all-courses", action="store_true", help="stress-test across 18 SM64 courses")
    p_dif = sub.add_parser("diff", help="run custom replay against /task/game and the 1996 baseline")
    p_dif.add_argument("replay", help="path to controller replay .txt")
    p_dif.add_argument("--frames", type=int, default=0, help="override frame count")
    sub.add_parser("restore-assets", help="restore missing SM64 assets from the offline archive")
    p_run = sub.add_parser("run", help="run one or --all public courses and print hardware cost breakdown")
    p_run.add_argument("workload", nargs="?", default=None, help="public course ID (bob, wf, jrb, ddd, bitfs, rr)")
    p_run.add_argument("--all", action="store_true", help="run all public workloads in parallel")
    p_run.add_argument("--frames", type=int, default=0, help="override frame count")
    p_run.add_argument("--top", type=int, default=0, help="include top-N function profile")
    p_run.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    p_prof = sub.add_parser("profile", help="attribute CPU/I-cache/D-cache/RDP/RDRAM hotspots on a course")
    p_prof.add_argument("workload", help="public course ID (bob, wf, jrb, ddd, bitfs, rr)")
    p_prof.add_argument("--frames", type=int, default=0, help="override frame count")
    p_prof.add_argument("--top", type=int, default=25, help="number of top functions/symbols to show")
    p_prof.add_argument("--brief", action="store_true", help="show only CPU function hotspots and summary")
    args = ap.parse_args()

    if args.cmd == "build":
        print(local_build(clean=args.clean))
        return
    if args.cmd == "restore-assets":
        restore_assets()
        return

    # Local fallback ONLY if grader exists locally and MEV_GRADER_URL is not configured
    if not os.environ.get("MEV_GRADER_URL") and pathlib.Path("/opt/mario-eval/tools/mev.py").is_file():
        os.execv(sys.executable, [sys.executable, "/opt/mario-eval/tools/mev.py", *sys.argv[1:]])

    if args.cmd == "workloads":
        call_grader(sys.argv[1:], skip_build=True)
    elif args.cmd == "check":
        if args.fast:
            local_build(quiet_stdout=True)
            call_grader(sys.argv[1:], skip_build=True)
        else:
            call_grader(sys.argv[1:], skip_build=False)
    elif args.cmd in ("run", "profile", "stress"):
        local_build(quiet_stdout=(args.cmd == "run" and getattr(args, "json", False)))
        call_grader(sys.argv[1:], skip_build=True)
    elif args.cmd == "diff":
        rp = pathlib.Path(args.replay)
        if not rp.is_file():
            sys.exit(f"replay file not found: {rp}")
        replay_text = rp.read_text(encoding="utf-8", errors="replace")
        local_build(quiet_stdout=True)
        call_grader(sys.argv[1:], skip_build=True, replay_text=replay_text)


if __name__ == "__main__":
    main()
