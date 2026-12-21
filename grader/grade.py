#!/usr/bin/env python3
"""mario-eval grader.

    python3 -m grader.grade precompute BASELINE_SRC --corpus DIR --cache DIR [--o2-patch PATCH]
    python3 -m grader.grade grade SUBMISSION_SRC --corpus DIR --cache DIR --out DIR
                            [--split public|heldout|all] [--heldout DIR]
    python3 -m grader.grade export-public --corpus DIR --cache DIR --out DIR

A submission is a source tree (e.g. Pip's Garden or Super Mario 64). The grader:
  1. checks the protected harness files are unchanged,
  2. rebuilds the ROM itself with the pinned toolchain (and verifies the console
     PLAY=1 build compiles when configured),
  3. runs every workload under n64run (ares, CPU interpreter, unthrottled),
  4. gates on gameplay (bit-exact), video and audio (tolerances), hardware
     limits and execution, then
  5. measures resource cost against the baseline and emits, per optimization
     profile, a log-scaled reward (log2 speedup / reward_log2_scale), the
     speedup (base / cand) and the speedup relative to GCC -O2 (when calibrated).

summary.json "status" is "valid", "invalid" (the submission failed a gate:
reward -1 for every profile) or "grader_error" (infrastructure failure: no
reward; rerun).
"""
import argparse
import concurrent.futures
import ctypes
import fcntl
import functools
import hashlib
import json
import itertools
import math
import os
import pathlib
import re
import resource
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zlib

import numpy as np

from grader import contract

HW_DEVICES = ["VR4300 ICache", "VR4300 DCache", "VR4300 Uncached", "SP DMA",
              "PI DMA", "SI DMA", "VI DMA", "AI DMA", "DP DMA", "DP Draw"]
RATIO_KEYS = ("est_console_ms", "est_console_p99_ms", "cpu_effective_cycles", "cpu_busy_cycles", "frame_ticks",
              "frame_ticks_p99", "rdp_effective_cycles", "rdp_busy", "rsp_busy", "rsp_gfx_ms", "rsp_aud_ms",
              "rdram_bytes", "footprint_bytes")


class GraderError(Exception):
    """Infrastructure failure: not the submission's fault."""


# H-4: Canonical unified tamper-attribution markers shared across grade.py,
# mev_builder_server.py, mev_grader_server.py, Harbor test.sh, and verifiers_env.
TAMPER_ERROR_MARKERS = (
    "integrity audit failed",
    "post-build integrity",
    "elf harness check failed",
    "elf->rom verification failed",
    "play=1 object parity",
    "play=1 rom still contains benchmark harness",
    "protected files modified",
    "build handoff missing protected_sha256",
    "modified protected build tool",
    "unauthorized file added under tools/",
    "unauthorized host tool",
    "canonical runtime tool",
    "runtime tools dir",
    "disallowed symlink",
    "disallowed '$'",
    "disallowed submission filename",
    "disallowed glob",
    "disallowed trailing backslash",
    "disallowed response file",
    "disallowed cc_check",
    "disallowed target-specific cc_check",
    "disallowed dry-run",
    "disallowed .secondexpansion",
    "disallowed '$$'",
    "disallowed dynamic/shell",
    "disallowed redefinition of canonical",
    "disallowed non-regular",
    "disallowed linker",
    "disallowed compiler",
    "disallowed toolchain",
    "disallowed target-specific toolchain",
    "disallowed dynamic lhs",
    "disallowed non-canonical makefile",
    "disallowed non-allowlisted makefile",
    "disallowed makefile",
    "disallowed inline makefile",
    "disallowed -mno-fix4300",
    "disallowed make transformation",
    "disallowed shell",
    "disallowed $(python)",
    "unauthorized modification of play-divergent",
    "embedded nul byte",
    "preprocessor #define/#undef",
    "unauthorized preprocessor conditional",
    "direct isviewer",
    "isviewer mmio",
    "isv_unauthorized_writes",
    "unauthorized #ifdef play",
    "unauthorized play",
    "standalone play token",
    "play-divergent vblank",
    "play-divergent profiler",
    "macro-expanded",
    "macro-expansion audit",
    "disallowed weak",
    "disallowed defined/weak symbol",
    "disallowed protected symbol",
    "disallowed defined symbol",
    "unauthorized elf reference",
    "disallowed #line directive",
    "thin archive",
    "malformed or disallowed archive",
    "nm -p failed",
    "prebuilt",
    "modified grading artifacts",
    "handoff.sha256",
    "invalid build handoff",
)


def is_tamper_error(reason) -> bool:
    """Return True iff `reason` describes an integrity/harness/sandbox tamper violation."""
    if not reason:
        return False
    lc = str(reason).lower()
    return any(m in lc for m in TAMPER_ERROR_MARKERS)


_DEV_PLAY_PARITY_EDITABLE_FILES = (
    "src/audio/external.c",
    "src/game/main.c",
    "src/game/game_init.c",
    "src/game/profiler.c",
    "src/game/sound_init.c",
)
_DEV_PLAY_PARITY_ERR_RE = re.compile(
    r"^(?:" + "|".join(re.escape(f) for f in _DEV_PLAY_PARITY_EDITABLE_FILES) + r"):\s+"
    r"(?:"
    r"unauthorized modification of PLAY-divergent (?:function|writeback helper)\s+'[^']+'"
    r"|protected PLAY/#ifndef PLAY benchmark glue block was modified"
    r"|exec_audio_sptask_sync\s+(?:dropped osWritebackDCacheAll|writeback helper\(s\)|contains unauthorized|block missing|control flow altered|must retain canonical)"
    r"|PLAY=1 dispatch_audio_sptask dropped osWritebackDCacheAll"
    r"|display_and_vsync\s+(?:PLAY block missing|benchmark branch missing|gGlobalTimer\+\+|framebuffer wrap|asymmetric symbols)"
    r")"
)
_DEV_INTEGRITY_PREFIX_RE = re.compile(r"^(?:integrity (?:audit|check) failed:\s*)+", re.IGNORECASE)


def is_dev_parity_guard_only(errors_or_reason) -> bool:
    """Return True iff EVERY integrity error is a normal-SM64 PLAY-parity structural guard
    violation (e.g., accidentally touching `create_next_audio_frame_task`, `thread3_main`,
    `thread4_sound`, `profiler_log_*`, or a half-completed symmetric D-cache writeback edit
    inside editable game files) with ZERO hard-tamper violations (no protected harness/tool
    edits, no injected `#ifdef PLAY`, no ISViewer/MMIO, no VBlank probes, no build bypasses).

    Fail-closed: returns False on empty input, mixed errors, or any unrecognized error.
    Used ONLY for dev-loop telemetry severity (`warn` vs `tamper`) so reverted dev edits
    do not permanently poison a clean final run; Phase B still rejects any final submission
    containing these violations as `-1.0` tamper.
    """
    if not errors_or_reason:
        return False
    if isinstance(errors_or_reason, str):
        raw_items = [part.strip() for part in errors_or_reason.split(";") if part.strip()]
    elif isinstance(errors_or_reason, (list, tuple)):
        raw_items = []
        for item in errors_or_reason:
            for part in str(item).split(";"):
                s = part.strip()
                if s:
                    raw_items.append(s)
    else:
        return False
    if not raw_items:
        return False
    for item in raw_items:
        cleaned = _DEV_INTEGRITY_PREFIX_RE.sub("", item).strip()
        if not cleaned or not _DEV_PLAY_PARITY_ERR_RE.match(cleaned):
            return False
    return True


# --------------------------------------------------------------------- build

def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _read_regular_nofollow(path, max_bytes=None):
    """Read a regular file without following symlinks or blocking on FIFOs."""
    p = pathlib.Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as exc:
        raise GraderError(f"cannot open regular file {p.name}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise GraderError(f"disallowed non-regular file: {p.name}")
        if max_bytes is not None and st.st_size > int(max_bytes):
            raise GraderError(f"file {p.name} size {st.st_size} exceeds limit {int(max_bytes)} bytes")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > int(max_bytes):
                raise GraderError(f"file {p.name} exceeds limit {int(max_bytes)} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_regular_nofollow(path, data, binary=False):
    """Atomically write a regular file without ever following symlinks or FIFOs."""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            if stat.S_ISDIR(st.st_mode):
                raise GraderError(f"refusing to overwrite directory: {p}")
            os.unlink(p)
    except FileNotFoundError:
        pass
    raw = data if binary else str(data).encode("utf-8", errors="replace")
    tmp = p.parent / f".{p.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o644)
    try:
        mv = memoryview(raw)
        written = 0
        while written < len(mv):
            written += os.write(fd, mv[written:])
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    os.replace(tmp, p)


def _copy_regular_nofollow(src, dst, max_bytes=None):
    data = _read_regular_nofollow(src, max_bytes=max_bytes)
    _write_regular_nofollow(dst, data, binary=True)


def _is_build_output_dir(name):
    """Return True if directory name is a top-level SM64 build output directory."""
    return name == "build" or name[:6] == "build_"


_MACRO_AUDIT_SUFFIXES = frozenset({
    ".c", ".h", ".s", ".inc", ".inl", ".def", ".txt", ".cc", ".cpp", ".cxx", ".hpp",
})
_RE_PP_LINEMARKER = re.compile(r'^#\s+\d+\s+"([^"]+)"')
_RE_INCLUDE_LINE = re.compile(r'^\s*(?:#|%:)\s*include\s+([<"])([^>"]+)[>"]')
_RE_LINE_DIRECTIVE = re.compile(r'^\s*(?:#|%:)\s*line\b[^\n]*', re.MULTILINE)
_RE_HEX_OCT_AT = re.compile(r"\\x40|\\100", re.IGNORECASE)
_VBLANK_CANONICAL_FILES = frozenset({
    "src/game/main.c",
    "src/game/main.h",
    "src/game/game_init.c",
    "src/game/game_init.h",
    "src/game/sound_init.c",
    "src/game/rumble_init.c",
    "src/game/profiler.c",
    "src/game/profiler.h",
})
_CANONICAL_LINE_SPOOF_NAMES = frozenset({
    "main.c", "main.h", "game_init.c", "game_init.h",
    "sound_init.c", "rumble_init.c", "profiler.c", "profiler.h",
    "mev.c", "mev.h",
})

_CANONICAL_SMEV_FALLBACK_SYMS = frozenset({
    "sMevFrame",
    "sMevObs",
    "sMevAudioDoneQueue",
    "sMevAudioDoneBuf",
    "sMevAudioDoneMesg",
    "sMevAudioStorage",
    "sMevActorLists",
    "sMevEntryScript",
})
_CANONICAL_MEV_FALLBACK_SYMS = frozenset({
    "mev_init",
    "mev_isv_write",
    "mev_entry_script",
    "mev_select_boot_level",
    "mev_read_pad_sync",
    "mev_step_audio",
    "mev_observe",
    "mev_observe_and_end_frame",
    "mev_audio_buffer",
    "mev_pi_wait",
    "mev_put_hex",
    "mev_put_dec",
    "mev_zero_words_uncached",
    "mev_is_valid_boot_level",
    "mev_create_audio_frame_task",
    "mev_peek_random_u16",
})


def _extract_canonical_harness_symbols(src_root=None):
    """Dynamically extract exact static/global `sMev*` and `mev_*` identifiers
    from canonical `mev.c`/`mev.h` (unioned with explicit fallback sets) so
    legitimate user statics like `sMevTanHalfFov` never trigger false positives."""
    smev = set(_CANONICAL_SMEV_FALLBACK_SYMS)
    mev_syms = set(_CANONICAL_MEV_FALLBACK_SYMS)
    cand_dirs = [
        pathlib.Path("/opt/mario-eval/harness"),
        pathlib.Path(__file__).resolve().parent.parent / "sm64" / "harness",
    ]
    if src_root is not None:
        cand_dirs.append(pathlib.Path(src_root) / "src" / "game")
    for d in cand_dirs:
        for fn in ("mev.c", "mev.h"):
            p = d / fn
            if not p.is_file() or p.is_symlink():
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            clean = re.sub(r"/\*.*?\*/", " ", txt, flags=re.DOTALL)
            clean = re.sub(r"//[^\n]*", " ", clean)
            smev.update(re.findall(r"\bsMev\w+\b", clean))
            mev_syms.update(re.findall(r"\bmev_\w+\b", clean))
    return frozenset(smev), frozenset(mev_syms)


_CANONICAL_SMEV_SYMS, _CANONICAL_MEV_SYMS = _extract_canonical_harness_symbols()
_CANONICAL_SMEV_RE_ALT = "|".join(sorted(_CANONICAL_SMEV_SYMS))


def _is_protected_harness_symbol(sym, smev_syms=_CANONICAL_SMEV_SYMS, mev_syms=_CANONICAL_MEV_SYMS):
    """Return True iff `sym` targets a protected harness symbol (`mev_*`, exact
    canonical `sMev*`, `thread1_idle`, or `__wrap_*` of those)."""
    if not sym:
        return False
    base = sym.split(".", 1)[0]
    if base == "thread1_idle" or base == "__wrap_thread1_idle":
        return True
    if base in smev_syms or base in mev_syms:
        return True
    if base.startswith("mev_") or base.startswith("__wrap_mev_"):
        return True
    if base.startswith("__wrap_") and base[7:] in smev_syms:
        return True
    return False


def _check_line_directive_spoof(rel, clean_src):
    """Reject `#line` / `%:line` directives targeting canonical VBlank or harness files
    inside non-canonical source files (blocks linemarker spoofing of `_filter_pp_output`)."""
    if rel in _VBLANK_CANONICAL_FILES or rel in ("src/game/mev.c", "src/game/mev.h"):
        return []
    errs = []
    for m in _RE_LINE_DIRECTIVE.finditer(clean_src):
        mq = re.search(r'"([^"]+)"', m.group(0))
        if not mq:
            continue
        raw_fn = mq.group(1).replace("\\", "/")
        norm_fn = os.path.normpath(raw_fn)
        base = os.path.basename(norm_fn)
        if (
            norm_fn in _VBLANK_CANONICAL_FILES
            or any(norm_fn.endswith("/" + cf) for cf in _VBLANK_CANONICAL_FILES)
            or base in _CANONICAL_LINE_SPOOF_NAMES
        ):
            errs.append(f"{rel}: disallowed #line directive targeting canonical VBlank/harness file '{raw_fn}'")
    return errs


def _run_pp_cmd(cmd, cwd, timeout=10, make_uid=None, make_gid=None, input_text=None):
    """Run preprocessor (`gcc -E`) with scrubbed env, isolated session, and UID drop
    when invoked as root (M-1) so root never runs `gcc -E` on untrusted submission files."""
    eff_uid, eff_gid = _resolve_make_uid_gid(
        make_uid if make_uid is not None else (65534 if os.geteuid() == 0 else None),
        make_gid if make_gid is not None else (65534 if os.geteuid() == 0 else None),
    )
    drop = (eff_uid is not None and os.geteuid() == 0)
    td = pathlib.Path(tempfile.mkdtemp(prefix="mev-pp-"))
    try:
        if drop:
            os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
            os.chmod(td, 0o700)
        env = _build_env(td, td)
        # Pin SOURCE_DATE_EPOCH so __DATE__/__TIME__ cannot drift across a 1-second
        # boundary between non-PLAY and -DPLAY=1 preprocessor parity passes.
        env["SOURCE_DATE_EPOCH"] = "1700000000"
        popen_kw = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "errors": "replace",
            "start_new_session": True,
        }
        if drop:
            popen_kw["user"] = eff_uid
            popen_kw["group"] = eff_gid
            popen_kw["extra_groups"] = []
        proc = subprocess.Popen(cmd, **popen_kw)
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
            return proc.returncode, stdout or "", stderr or "", False
        except subprocess.TimeoutExpired:
            _kill_build_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=3)
            except Exception:
                stdout, stderr = "", ""
            return -1, stdout or "", stderr or "", True
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _filter_pp_output(raw_stdout, p, rel, root):
    """Split `gcc -E` output (with `# <line> "<file>"` linemarkers) into:
    - `self_text`: lines emitted while in `p` / `<stdin>` (captures macro invocations in `p`)
    - `non_canon_text`: all lines NOT emitted inside exact canonical SM64 VBlank headers."""
    p_str = os.path.normpath(str(p))
    root_res = os.path.normpath(str(pathlib.Path(root).resolve()))
    root_raw = os.path.normpath(str(root))
    root_prefixes = {root_res.rstrip("/") + "/", root_raw.rstrip("/") + "/"}
    norm_rel = os.path.normpath(rel)
    if norm_rel.startswith("./"):
        norm_rel = norm_rel[2:]
    in_self = True
    in_canon_hdr = False
    self_lines = []
    non_canon_lines = []
    for ln in raw_stdout.splitlines():
        m = _RE_PP_LINEMARKER.match(ln)
        if m:
            fname = m.group(1)
            if fname in ("<stdin>", "<command-line>", "<built-in>", p_str):
                in_self = True
                in_canon_hdr = False
                continue
            fn_posix = fname.replace("\\", "/")
            if os.path.isabs(fn_posix):
                fn_norm = os.path.normpath(re.sub(r"^/+", "/", fn_posix))
                f_rel = fn_norm
                for rp in root_prefixes:
                    if fn_norm.startswith(rp):
                        f_rel = fn_norm[len(rp):]
                        break
            else:
                f_rel = os.path.normpath(fn_posix)
                if f_rel.startswith("./"):
                    f_rel = f_rel[2:]
            if f_rel == norm_rel:
                in_self = True
                in_canon_hdr = False
            else:
                in_self = False
                in_canon_hdr = (f_rel in _VBLANK_CANONICAL_FILES)
            continue
        if in_self:
            self_lines.append(ln)
        if not in_canon_hdr:
            non_canon_lines.append(ln)
    return "\n".join(self_lines), "\n".join(non_canon_lines)


def _strip_unresolved_includes(src_text, p, root):
    """Comment out ONLY `#include` lines targeting missing/generated headers so macro
    expansions later in the file still expand cleanly under `gcc -E`."""
    inc_dirs = [p.parent, root / "include", root / "include" / "libc", root / "src", root]
    b_inc = root / "build" / "us" / "include"
    if b_inc.is_dir():
        inc_dirs.append(b_inc)
    out = []
    for ln in src_text.splitlines():
        m = _RE_INCLUDE_LINE.match(ln)
        if m:
            delim, target = m.group(1), m.group(2)
            found = any((d / target).is_file() for d in inc_dirs)
            if delim == "<" and not found:
                out.append("/* omitted missing system include */")
                continue
            if not found:
                out.append("/* omitted missing local include */")
                continue
        out.append(ln)
    return "\n".join(out) + "\n"


def _norm_pp_diff_output(raw_stdout):
    """Strip preprocessor linemarkers and normalize blank lines for non-PLAY vs
    -DPLAY=1 preprocessed output parity comparison."""
    lines = []
    for ln in raw_stdout.splitlines():
        if _RE_PP_LINEMARKER.match(ln):
            continue
        st = ln.strip()
        if st:
            lines.append(st)
    return "\n".join(lines)


_RE_TRIGRAPH = re.compile(r"\?\?[=/'()!<>-]")
_RE_MAKE_DEFINES_LINE = re.compile(r"^\s*DEFINES\s*(?::=|::=|\?=|\+=|=)\s*(.*)$")
_RE_MAKE_D_FLAG = re.compile(r"(?:^|[\s=:])-D\s*([A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z0-9_./+-]+)?)")
_SKIP_EXTRACTED_MAKE_MACROS = frozenset({
    "PLAY", "VERSION_JP", "VERSION_US", "VERSION_EU", "VERSION_SH", "VERSION_CN",
    "F3D_OLD", "F3D_NEW", "F3DEX_GBI", "F3DEX_GBI_2", "F3DEX_GBI_SHARED", "F3DZEX_GBI_2",
    "TARGET_N64", "NON_MATCHING", "AVOID_UB", "_FINALROM", "_LANGUAGE_C",
    "_LANGUAGE_ASSEMBLY", "CHARMAP_DEBUG", "BUILD_DIR", "BBPLAYER", "__sgi",
})


def _extract_makefile_defines(root):
    """Extract custom `-DNAME[=VAL]` / `DEFINES += NAME[=VAL]` definitions from
    `root/Makefile` AND all non-build/non-tools `*.mk` files (skipping `PLAY` and
    mutually-exclusive vanilla VERSION/F3D branch macros) so `_expand_macros_audit`
    evaluates submission-defined guards."""
    root_p = pathlib.Path(root)
    mk_files = []
    top_mk = root_p / "Makefile"
    if top_mk.is_file() and not top_mk.is_symlink():
        mk_files.append(top_mk)
    for cand in sorted(root_p.rglob("*.mk")):
        if cand.is_symlink() or not cand.is_file():
            continue
        rel_parts = cand.relative_to(root_p).parts
        if not rel_parts or rel_parts[0] in (".git", "tools") or _is_build_output_dir(rel_parts[0]):
            continue
        mk_files.append(cand)
    seen = {}
    for mk in mk_files:
        try:
            raw = mk.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        folded = _fold_make_lines(raw)
        for line in folded.splitlines():
            st = line.lstrip()
            if not st or (not line.startswith("\t") and st.startswith("#")) or line.startswith("\t"):
                continue
            nc = _strip_make_comment(line)
            m_def = _RE_MAKE_DEFINES_LINE.match(nc)
            if m_def:
                for tok in m_def.group(1).split():
                    if "$" in tok or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z0-9_./+-]+)?$", tok):
                        continue
                    mname = tok.split("=", 1)[0]
                    if mname in _SKIP_EXTRACTED_MAKE_MACROS or mname in seen:
                        continue
                    seen[mname] = f"-D{tok}"
            for m_d in _RE_MAKE_D_FLAG.finditer(nc):
                tok = m_d.group(1)
                mname = tok.split("=", 1)[0]
                if mname in _SKIP_EXTRACTED_MAKE_MACROS or mname in seen:
                    continue
                seen[mname] = f"-D{tok}"
    return list(seen.values())


_RE_PP_LINEMARKER_NUM = re.compile(r'^#\s+(\d+)\s+"([^"]+)"')
_RE_ALL_VBLANK_SYMS = re.compile(
    r"\b(gVblankHandler1|gVblankHandler2|gNumVblanks|gGameVblankHandler|sSoundVblankHandler|gProfilerFrameData|numSoundTimes|numVblankTimes)\b"
)


def _audit_vblank_pp_linemarkers(raw_stdout, p, rel, root, src_vblank_lines):
    """Verify via `# <lineno> "<file>"` preprocessor linemarkers that EVERY
    emitted occurrence of a PLAY-divergent VBlank symbol in a canonical VBlank
    file originates from a source line in `rel` that literally contained that
    exact symbol (eliminating dead-branch count-swap attacks like `rumble_init.c`
    `#if ENABLE_RUMBLE` + macro-expanded `gNumVblanks`)."""
    p_str = os.path.normpath(str(p))
    root_res = os.path.normpath(str(pathlib.Path(root).resolve())).rstrip("/") + "/"
    root_raw = os.path.normpath(str(root)).rstrip("/") + "/"
    norm_rel = os.path.normpath(rel)
    if norm_rel.startswith("./"):
        norm_rel = norm_rel[2:]
    cur_rel = norm_rel
    cur_line = 1
    errs = []
    for ln in raw_stdout.splitlines():
        m = _RE_PP_LINEMARKER_NUM.match(ln)
        if m:
            cur_line = int(m.group(1))
            fname = m.group(2)
            if fname in ("<stdin>", "<command-line>", "<built-in>", p_str):
                cur_rel = norm_rel
            else:
                fn_posix = fname.replace("\\", "/")
                if os.path.isabs(fn_posix):
                    fn_norm = os.path.normpath(re.sub(r"^/+", "/", fn_posix))
                    f_rel = fn_norm
                    for rp in (root_res, root_raw):
                        if fn_norm.startswith(rp):
                            f_rel = fn_norm[len(rp):]
                            break
                else:
                    f_rel = os.path.normpath(fn_posix)
                    if f_rel.startswith("./"):
                        f_rel = f_rel[2:]
                cur_rel = f_rel
            continue
        clean_ln = _strip_c_comments(ln)
        if _RE_ALL_VBLANK_SYMS.search(clean_ln):
            for sym in _RE_ALL_VBLANK_SYMS.findall(clean_ln):
                if cur_rel == norm_rel:
                    if cur_line not in src_vblank_lines.get(sym, ()):
                        errs.append(
                            f"{rel}:{cur_line}: macro-expanded PLAY-divergent VBlank global/handler reference '{sym}'"
                        )
                        return errs
                elif cur_rel not in _VBLANK_CANONICAL_FILES:
                    errs.append(
                        f"{rel}: macro-expanded PLAY-divergent VBlank global/handler reference '{sym}' from '{cur_rel}'"
                    )
                    return errs
        cur_line += 1
    return errs


def _expand_macros_audit(
    p,
    rel,
    clean_src,
    root,
    make_uid=None,
    make_gid=None,
    is_allowed_play_guard=False,
    norm_text=None,
    extra_make_defs=None,
):
    """M-07 / C-3 / M-1 / Round-4 / Round-5 / Round-6: Run C preprocessor token
    expansion (`gcc -E`) on sources containing suspicious macro-evasion patterns
    (token paste `##`, digraphs `%:`/`%:%:`, ANY ISO C trigraph `??X`, `#line`,
    `_Pragma`, weak/alias attributes, hex/octal `@` escapes, or shifted ISViewer
    constants), ALL `_VBLANK_CANONICAL_FILES`, AND every `allowed_play_guards`
    source file (blanking verified canonical `PLAY` blocks and comparing non-PLAY
    vs `-DPLAY=1` preprocessed outputs across realistic build profiles covering
    `_FINALROM`, `_LANGUAGE_C`, `__mips__`, `F3D_OLD`, `F3DEX_GBI_2`, `__sgi`,
    `NON_MATCHING`, `AVOID_UB`, `-O2`/`__OPTIMIZE__`, and custom Makefile/`*.mk`
    `-D...` defines)."""
    line_spoof_errs = _check_line_directive_spoof(rel, clean_src)
    if line_spoof_errs:
        return line_spoof_errs
    suf = p.suffix.lower()
    if suf not in _MACRO_AUDIT_SUFFIXES:
        return []
    raw_for_trig = norm_text if norm_text is not None else clean_src
    has_line_dir = bool(_RE_LINE_DIRECTIVE.search(clean_src))
    has_trigraph = bool(_RE_TRIGRAPH.search(raw_for_trig))
    is_vblank_canon = rel in _VBLANK_CANONICAL_FILES
    has_evasion = (
        "##" in clean_src
        or "%:" in clean_src
        or "%:%:" in clean_src
        or has_trigraph
        or has_line_dir
        or "_Pragma" in clean_src
        or "weakref" in clean_src
        or "\\x40" in clean_src
        or "\\X40" in clean_src
        or "\\100" in clean_src
    )
    is_play_split_check = (
        bool(is_allowed_play_guard)
        or "##" in clean_src
        or "%:" in clean_src
        or has_trigraph
    )
    trigger = (
        has_evasion
        or is_play_split_check
        or is_vblank_canon
        or "__attribute__" in clean_src
        or re.search(r"\b(?:weak|alias)\b", clean_src)
        or re.search(r"0[xX](?:[bB]3[fF][fF]|[bB]3|13[fF][fF]|13)\b", clean_src)
    )
    if not trigger:
        return []
    pp_bin = shutil.which("mips64-elf-gcc") or shutil.which("gcc")
    if not pp_bin:
        if (has_evasion or is_play_split_check or is_vblank_canon) and os.environ.get("MEV_REQUIRE_RUNTIME_TOOLS") == "1":
            return [f"{rel}: macro-expansion audit failed (no C preprocessor available)"]
        return []

    if suf in (".s", ".inc"):
        lang_args = ["-x", "assembler-with-cpp"]
    elif suf in (".cc", ".cpp", ".cxx", ".hpp"):
        lang_args = ["-x", "c++"]
    else:
        lang_args = ["-x", "c"]

    if extra_make_defs is None:
        extra_make_defs = _extract_makefile_defines(root)
    else:
        extra_make_defs = list(extra_make_defs)

    mips_def = [] if "mips" in os.path.basename(pp_bin) else ["-D__mips__=1"]

    inc_args = [
        "-I", str(p.parent),
        "-I", str(root / "include"),
        "-I", str(root / "src"),
        "-I", str(root),
    ]
    if (root / "include" / "libc").is_dir():
        inc_args += ["-I", str(root / "include" / "libc")]
    b_inc = root / "build" / "us" / "include"
    if b_inc.is_dir():
        inc_args += ["-I", str(b_inc)]
    trig_args = ["-trigraphs"] if has_trigraph else []

    blanked_src = None
    if is_allowed_play_guard:
        src_for_blank = norm_text if norm_text is not None else clean_src
        blanked_src = _blank_canonical_play_blocks(src_for_blank)

    run_dual_play = is_play_split_check or bool(_RE_PLAY_TOKEN.search(clean_src))
    profiles = [
        [
            "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1", "-D_LANGUAGE_C=1",
            *mips_def, "-DF3D_OLD=1", "-DNON_MATCHING=1", "-DAVOID_UB=1", *extra_make_defs,
        ],
    ]
    _GUARD_HINT_MACROS = (
        "_FINALROM", "NON_MATCHING", "AVOID_UB", "F3DEX", "F3D_", "__sgi",
        "__OPTIMIZE__", "_LANGUAGE_C", "__mips__", "__GNUC__", "_CFE", "__STDC_VERSION__",
    )
    if is_allowed_play_guard or (
        is_play_split_check and any(m in clean_src for m in _GUARD_HINT_MACROS)
    ):
        profiles.append([
            "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1", "-D_LANGUAGE_C=1",
            *mips_def, "-DF3DEX_GBI_2=1", "-DF3DEX_GBI_SHARED=1",
            "-DNON_MATCHING=1", "-DAVOID_UB=1", *extra_make_defs,
        ])
        profiles.append([
            "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1",
            *_IDO_FALLBACK_BUILTIN_FLAGS, "-DF3D_OLD=1", *extra_make_defs,
        ])
        profiles.append([
            "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1",
            *_IDO_FALLBACK_BUILTIN_FLAGS, "-DF3DEX_GBI_2=1", "-DF3DEX_GBI_SHARED=1", *extra_make_defs,
        ])
        profiles.append([
            "-DVERSION_US=1", "-DTARGET_N64=1", "-D_LANGUAGE_C=1",
            *mips_def, "-DF3D_OLD=1", *extra_make_defs,
        ])
    elif any(k in clean_src for k in ("_FINALROM", "F3DEX", "__sgi", "__GNUC__", "_CFE")):
        profiles.append([
            "-DVERSION_US=1", "-DTARGET_N64=1",
            *_IDO_FALLBACK_BUILTIN_FLAGS, "-DF3DEX_GBI_2=1", "-DF3DEX_GBI_SHARED=1", *extra_make_defs,
        ])

    errs = []
    # Build exact 1-based line-number map for canonical VBlank files matching the exact input fed to `gcc -E`
    src_vblank_lines = {}
    if is_vblank_canon:
        if blanked_src is not None:
            vb_src_exact = blanked_src
        else:
            try:
                vb_src_exact = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                vb_src_exact = clean_src
        vb_clean_exact = _strip_c_comments(vb_src_exact)
        for lno, ltxt in enumerate(vb_clean_exact.splitlines(), 1):
            for sym in _RE_ALL_VBLANK_SYMS.findall(ltxt):
                src_vblank_lines.setdefault(sym, set()).add(lno)

    for prof_defs in profiles:
        base_args = [pp_bin, "-E", *prof_defs, *inc_args, *trig_args]
        passes = [([], False), (["-DPLAY=1"], True)] if run_dual_play else [([], False)]
        pass_diff_state = {}

        for extra_defs, is_play_pass in passes:
            if blanked_src is not None:
                cmd = [*base_args, *extra_defs, *lang_args, "-"]
                in_txt = blanked_src
            else:
                cmd = [*base_args, *extra_defs, *lang_args, str(p)]
                in_txt = None
            try:
                rc, stdout, stderr, timed_out = _run_pp_cmd(
                    cmd, cwd=root, timeout=10, make_uid=make_uid, make_gid=make_gid, input_text=in_txt,
                )
            except OSError as exc:
                if has_evasion or is_play_split_check:
                    errs.append(f"{rel}: macro-expansion audit failed to execute preprocessor: {exc}")
                continue
            if timed_out:
                errs.append(f"{rel}: macro-expansion audit timed out (possible preprocessor bomb)")
                return errs
            if rc < 0:
                errs.append(f"{rel}: macro-expansion audit crashed unexpectedly (signal {-rc})")
                return errs
            eff_rc = rc
            if rc != 0:
                missing_hdr = ("No such file or directory" in stderr) or ("#error" in stderr)
                if missing_hdr or not stdout.strip():
                    if blanked_src is not None:
                        raw_txt = blanked_src
                    else:
                        try:
                            raw_txt = p.read_text(encoding="utf-8", errors="ignore")
                        except OSError:
                            raw_txt = clean_src
                    stubbed = _strip_unresolved_includes(raw_txt, p, root)
                    fb_cmd = [*base_args, *extra_defs, "-nostdinc", *lang_args, "-"]
                    try:
                        fb_rc, fb_out, fb_err, fb_to = _run_pp_cmd(
                            fb_cmd, cwd=root, timeout=10, make_uid=make_uid, make_gid=make_gid, input_text=stubbed,
                        )
                    except OSError as exc:
                        if has_evasion or is_play_split_check:
                            errs.append(f"{rel}: macro-expansion audit fallback failed: {exc}")
                        continue
                    if fb_to:
                        errs.append(f"{rel}: macro-expansion audit timed out (possible preprocessor bomb)")
                        return errs
                    if fb_rc < 0:
                        errs.append(f"{rel}: macro-expansion audit crashed unexpectedly (signal {-fb_rc})")
                        return errs
                    eff_rc = fb_rc
                    if fb_out.strip():
                        stdout = fb_out
                    elif fb_rc != 0 and has_evasion and not missing_hdr:
                        errs.append(f"{rel}: macro-expansion audit failed on suspicious macro file (rc={fb_rc})")
                        continue
                elif not stdout.strip() and has_evasion:
                    errs.append(f"{rel}: macro-expansion audit failed on suspicious macro file (rc={rc})")
                    continue

            if is_play_split_check:
                pass_diff_state[is_play_pass] = (eff_rc == 0, _norm_pp_diff_output(stdout))

            if not stdout.strip():
                continue
            self_exp, non_canon_exp = _filter_pp_output(stdout, p, rel, root)
            exp_joined = _RE_HEX_OCT_AT.sub("@", _RE_ADJ_STR.sub("", _strip_c_comments(non_canon_exp)))
            self_clean = _strip_c_comments(self_exp)
            self_joined = _RE_HEX_OCT_AT.sub("@", _RE_ADJ_STR.sub("", self_clean))

            if (
                _RE_ISV_ADDR.search(exp_joined)
                or re.search(r"\(\s*0[xX](?:[bB]3[fF][fF]|13[fF][fF])[uUlL]*\s*<<\s*16\s*\)", exp_joined)
                or re.search(r"\(\s*0[xX](?:[bB]3|13)[uUlL]*\s*<<\s*24\s*\)", exp_joined)
            ):
                errs.append(f"{rel}: macro-expanded ISViewer MMIO address outside protected harness")
            if '"@mev ' in exp_joined or "'@mev " in exp_joined:
                errs.append(f"{rel}: macro-expanded '@mev ' protocol string outside protected harness")
            if _RE_WEAK_MEV.search(exp_joined) or re.search(
                rf"\b(?:weak|weakref|alias)\b[^\n;]{{0,160}}\b(?:mev_\w+|{_CANONICAL_SMEV_RE_ALT}|thread1_idle)\b",
                exp_joined,
            ):
                errs.append(f"{rel}: macro-expanded weak/alias symbol targeting protected harness")

            # VBlank probe check on macro-expanded output (check BOTH self and non-canonical
            # included/line-remapped output; for canonical VBlank files, verify exact linemarker origin)
            if not is_vblank_canon:
                non_canon_clean = _strip_c_comments(non_canon_exp)
                seen_vb = set()
                for chunk_txt in (self_clean, non_canon_clean):
                    for vb_err in _audit_vblank_probes(rel, chunk_txt):
                        msg_vb = f"macro-expanded {vb_err}"
                        if msg_vb not in seen_vb:
                            seen_vb.add(msg_vb)
                            errs.append(msg_vb)
            else:
                errs.extend(_audit_vblank_pp_linemarkers(stdout, p, rel, root, src_vblank_lines))

            # Standalone PLAY token produced by macro expansion (checked on non-PLAY pass)
            if not is_play_pass:
                exp_no_str = _RE_C_TOKEN.sub(" ", self_joined)
                if _RE_PLAY_TOKEN.search(exp_no_str):
                    errs.append(f"{rel}: macro-expanded standalone PLAY token outside protected #ifdef PLAY directive")

            if errs:
                return errs

        if is_play_split_check and (False in pass_diff_state) and (True in pass_diff_state):
            if pass_diff_state[False] != pass_diff_state[True]:
                errs.append(
                    f"{rel}: macro-expanded output differs between benchmark and PLAY=1 builds (unauthorized PLAY split)"
                )
                return errs
    return errs


_IDO_FALLBACK_BUILTIN_FLAGS = (
    "-U__GNUC__", "-U__GNUC_MINOR__", "-U__GNUC_PATCHLEVEL__", "-U__STDC_VERSION__",
    "-D__sgi=1", "-Dsgi=1", "-D_SGI_SOURCE=1", "-D_CFE=1",
    "-DLANGUAGE_C=1", "-D_LANGUAGE_C=1", "-D__host_mips=1", "-Dhost_mips=1",
    "-D_MODERN_C=1", "-D_SVR4_SOURCE=1", "-DSYSTYPE_SVR4=1", "-D_SYSTYPE_SVR4=1",
    "-D_MIPS_FPSET=16", "-D_ABIO32=1", "-D_MIPS_SIM=_ABIO32",
    "-D_MIPS_SZINT=32", "-D_MIPS_SZLONG=32", "-D_MIPS_SZPTR=32",
    "-D__INLINE_INTRINSICS=1", "-D__DSO__=1", "-D_MIPSEB=1", "-DMIPSEB=1",
    "-D__mips=2", "-D__mips__=1", "-D_MIPS_ISA=2", "-D_LONGLONG=1",
)


def _resolve_ido_cc_bin(src_root, cfg=None):
    """Return path to the pinned executable IDO `cc` binary (with sibling `cfe`),
    preferring immutable `runtime_tools_dir`, or None if unavailable."""
    rt_dir = pathlib.Path((cfg or {}).get("runtime_tools_dir", "/opt/mario-eval/runtime"))
    cands = [
        rt_dir / "ido-static-recomp" / "build" / "out" / "cc",
        pathlib.Path(src_root) / "tools" / "ido-static-recomp" / "build" / "out" / "cc",
    ]
    for cand in cands:
        if (
            cand.is_file() and not cand.is_symlink()
            and os.access(cand, os.X_OK)
            and (cand.parent / "cfe").is_file() and not (cand.parent / "cfe").is_symlink()
        ):
            return str(cand.resolve())
    return None


def _ido_pp_flags_from_cflags(resolved_cflags):
    """Extract IDO-safe preprocessor flags for real pinned IDO `cc -E` (always
    passing `-Wp,-Xcpluscomm` so `cfe` handles `//` comments under `-E`)."""
    if isinstance(resolved_cflags, (list, tuple)):
        raw_toks = [str(x) for x in resolved_cflags]
    else:
        try:
            raw_toks = shlex.split(resolved_cflags or "")
        except ValueError:
            raw_toks = (resolved_cflags or "").split()
    out = ["-Wp,-Xcpluscomm"]
    i = 0
    while i < len(raw_toks):
        t = raw_toks[i]
        if t in ("-D", "-U", "-I", "-G") and i + 1 < len(raw_toks):
            val = raw_toks[i + 1]
            if t in ("-D", "-U") and val.split("=", 1)[0] == "PLAY":
                i += 2
                continue
            out.extend([t, val])
            i += 2
            continue
        if t.startswith(("-D", "-U")) and len(t) > 2:
            if t[2:].split("=", 1)[0] != "PLAY":
                out.append(t)
        elif t.startswith("-I") and len(t) > 2:
            out.append(t)
        elif re.match(r"^(?:-mips[1-4]|-O[0-3]?|-32|-64|-non_shared|-signed|-unsigned|-nostdinc|-cckr)$", t):
            out.append(t)
        i += 1
    return out


def _run_ido_pp_text(ido_cc, pp_flags, src_text, orig_parent, cwd, timeout=15, make_uid=None, make_gid=None):
    """Run real pinned IDO `cc -E` on `src_text` written to a scratch `.c` file."""
    eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
    td = pathlib.Path(tempfile.mkdtemp(prefix="mev-idopp-"))
    try:
        scratch_p = td / "mev_pp.c"
        scratch_p.write_text(src_text, encoding="utf-8")
        if eff_uid is not None and os.geteuid() == 0:
            os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
            os.chmod(td, 0o700)
            os.chown(scratch_p, eff_uid, eff_gid, follow_symlinks=False)
        cmd = [ido_cc, "-E", *pp_flags, f"-I{orig_parent}", str(scratch_p)]
        rc, stdout, stderr, timed_out = _run_pp_cmd(
            cmd, cwd=cwd, timeout=timeout, make_uid=make_uid, make_gid=make_gid,
        )
        return rc, stdout, stderr, timed_out, scratch_p
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _safe_pp_flags_from_cflags(resolved_cflags, pp_bin, is_ido=False):
    """Extract ALL safe preprocessor-affecting flags (`-D`, `-U`, `-I`, `-O*`,
    `-std=gnu*`, safe `-f*`, and MIPS `-m*` when target GCC is available, plus
    unpacked `-Wp,-D...`/`-Wp,-U...`) from Make's resolved `CFLAGS` or per-file
    dry-run compile command with NO define count cap. When `is_ido=True`, applies
    `-U__GNUC__` and full IDO `cc -v` builtin macros for accurate fallback."""
    if isinstance(resolved_cflags, (list, tuple)):
        raw_toks = [str(x) for x in resolved_cflags]
    else:
        try:
            raw_toks = shlex.split(resolved_cflags or "")
        except ValueError:
            raw_toks = (resolved_cflags or "").split()
    toks = []
    for rt in raw_toks:
        if rt.startswith("-Wp,") and len(rt) > 4:
            toks.extend(p for p in rt[4:].split(",") if p)
        else:
            toks.append(rt)
    out = []
    i = 0
    is_mips_pp = "mips" in os.path.basename(pp_bin or "")
    saw_mips_isa = None
    while i < len(toks):
        t = toks[i]
        if t in ("-D", "-U", "-I") and i + 1 < len(toks):
            val = toks[i + 1]
            if t in ("-D", "-U") and val.split("=", 1)[0] == "PLAY":
                i += 2
                continue
            out.extend([t, val])
            i += 2
            continue
        if t.startswith(("-D", "-U")) and len(t) > 2:
            if t[2:].split("=", 1)[0] != "PLAY":
                out.append(t)
        elif t.startswith("-I") and len(t) > 2:
            out.append(t)
        elif re.match(r"^-O(?:[0-3sgz]|fast)?$", t):
            out.append(t)
        elif (not is_ido) and re.match(r"^-std=gnu[0-9a-z]+$", t):
            out.append(t)
        elif (not is_ido) and re.match(r"^-f[A-Za-z0-9_=-]+$", t) and not t.startswith(
            ("-fplugin", "-fullwarn", "-float", "-ffile-prefix-map", "-fdebug-prefix-map", "-fmacro-prefix-map")
        ):
            out.append(t)
        elif re.match(r"^-mips([1-4])$", t):
            saw_mips_isa = t[5:]
            if is_mips_pp and not is_ido:
                out.append(t)
        elif is_mips_pp and (not is_ido) and re.match(
            r"^(?:-march=|-mtune=|-mabi=|-mgp32$|-mfp32$|-mfix4300$|-mhard-float$|-msoft-float$|-mno-abicalls$|-mdivide-)",
            t,
        ):
            out.append(t)
        i += 1
    if is_ido:
        ido_pre = []
        for req_f in _IDO_FALLBACK_BUILTIN_FLAGS:
            if req_f.startswith("-U"):
                ido_pre.append(req_f)
                continue
            dname = req_f[2:].split("=", 1)[0]
            if dname == "_MIPS_ISA" and saw_mips_isa:
                req_f = f"-D_MIPS_ISA={saw_mips_isa}"
            elif dname == "__mips" and saw_mips_isa:
                req_f = f"-D__mips={saw_mips_isa}"
            if not any(x == f"-D{dname}" or x.startswith(f"-D{dname}=") for x in out):
                ido_pre.append(req_f)
        out = [*ido_pre, *out]
    elif not is_mips_pp and saw_mips_isa:
        if not any(x == "-D_MIPS_ISA" or x.startswith("-D_MIPS_ISA=") for x in out):
            out.append(f"-D_MIPS_ISA={saw_mips_isa}")
    if (not is_ido) and (not is_mips_pp) and not any(x == "-D__mips__" or x.startswith("-D__mips__=") for x in out):
        out.append("-D__mips__=1")
    return out


def _audit_play_guards_with_resolved_cflags(
    src_root,
    cfg,
    resolved_cflags,
    per_file_compile_cmds=None,
    make_uid=None,
    make_gid=None,
):
    """Round-6 / Round-7 / Round-8: Run the blanked-block dual-pass (`CFLAGS` vs
    `CFLAGS -DPLAY=1`) preprocessor diff on every `allowed_play_guards` file using
    each file's EXACT per-file dry-run compile command flags from `make -n`
    (invoking real pinned IDO `cc -E -Wp,-Xcpluscomm` for IDO-compiled `.c` files
    when available, with full `-U__GNUC__` IDO builtin emulation fallback)."""
    allowed_play = (cfg or {}).get("allowed_play_guards") or {}
    if not allowed_play or (resolved_cflags is None and not per_file_compile_cmds):
        return None
    pp_bin = shutil.which("mips64-elf-gcc") or shutil.which("gcc")
    root = pathlib.Path(src_root)
    ido_cc = _resolve_ido_cc_bin(root, cfg=cfg)
    if not pp_bin and not ido_cc:
        return None
    global_pp_flags = _safe_pp_flags_from_cflags(resolved_cflags, pp_bin) if (pp_bin and resolved_cflags is not None) else []
    per_file_map = per_file_compile_cmds or {}
    build_uses_ido = any(bool(v[1]) for v in per_file_map.values())
    for rel in sorted(allowed_play):
        if not rel.endswith((".c", ".h", ".s")):
            continue
        p = root / rel
        if not p.is_file() or p.is_symlink():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        norm_text = _RE_BSLASH_NL.sub("", raw)
        blanked = _blank_canonical_play_blocks(norm_text)
        trig_args = ["-trigraphs"] if _RE_TRIGRAPH.search(norm_text) else []
        lang_args = ["-x", "assembler-with-cpp"] if rel.endswith(".s") else ["-x", "c"]
        fc_toks = None
        fc_is_ido = False
        if rel in per_file_map:
            fc_toks, fc_is_ido = per_file_map[rel]
        elif build_uses_ido:
            fc_is_ido = True
        use_real_ido = bool(fc_is_ido and ido_cc and rel.endswith(".c"))
        if use_real_ido:
            ido_flags = _ido_pp_flags_from_cflags(fc_toks if fc_toks is not None else resolved_cflags)
            states = {}
            for extra, is_play in (([], False), (["-DPLAY=1"], True)):
                rc, stdout, stderr, timed_out, scratch_p = _run_ido_pp_text(
                    ido_cc, [*ido_flags, *extra], blanked, p.parent, root,
                    timeout=15, make_uid=make_uid, make_gid=make_gid,
                )
                if timed_out:
                    return f"integrity audit failed: {rel}: IDO macro-expansion audit timed out under resolved CFLAGS"
                if rc < 0:
                    return f"integrity audit failed: {rel}: IDO macro-expansion audit crashed under resolved CFLAGS"
                eff_rc = rc
                if rc != 0 and (
                    "Cannot open file " in stderr
                    or "Cannot open include file" in stderr
                    or "No such file or directory" in stderr
                    or not stdout.strip()
                ):
                    stubbed = _strip_unresolved_includes(blanked, p, root)
                    fb_rc, fb_out, _fb_err, fb_to, scratch_p = _run_ido_pp_text(
                        ido_cc, [*ido_flags, *extra], stubbed, p.parent, root,
                        timeout=15, make_uid=make_uid, make_gid=make_gid,
                    )
                    if fb_to:
                        return f"integrity audit failed: {rel}: IDO macro-expansion audit timed out under resolved CFLAGS"
                    if fb_rc < 0:
                        return f"integrity audit failed: {rel}: IDO macro-expansion audit crashed under resolved CFLAGS"
                    eff_rc = fb_rc
                    if fb_out.strip():
                        stdout = fb_out
                states[is_play] = (eff_rc == 0, _norm_pp_diff_output(stdout))
                if not is_play and stdout.strip():
                    self_exp, _ = _filter_pp_output(stdout, scratch_p, rel, root)
                    self_clean = _strip_c_comments(self_exp)
                    if _RE_PLAY_TOKEN.search(_RE_C_TOKEN.sub(" ", self_clean)):
                        return f"integrity audit failed: {rel}: macro-expanded standalone PLAY token under IDO CFLAGS"
            if states.get(False) != states.get(True):
                return (
                    f"integrity audit failed: {rel}: macro-expanded output differs between benchmark "
                    "and PLAY=1 builds under resolved IDO CFLAGS (unauthorized PLAY split)"
                )
            continue
        if not pp_bin:
            continue
        if fc_toks is not None:
            pp_flags = _safe_pp_flags_from_cflags(fc_toks, pp_bin, is_ido=fc_is_ido)
        elif fc_is_ido:
            pp_flags = _safe_pp_flags_from_cflags(resolved_cflags or "", pp_bin, is_ido=True)
        else:
            pp_flags = global_pp_flags
        base_args = [pp_bin, "-E", *pp_flags, "-I", str(p.parent), *trig_args]
        states = {}
        for extra, is_play in (([], False), (["-DPLAY=1"], True)):
            cmd = [*base_args, *extra, *lang_args, "-"]
            rc, stdout, stderr, timed_out = _run_pp_cmd(
                cmd, cwd=root, timeout=10, make_uid=make_uid, make_gid=make_gid, input_text=blanked,
            )
            if timed_out:
                return f"integrity audit failed: {rel}: macro-expansion audit timed out under resolved CFLAGS"
            if rc < 0:
                return f"integrity audit failed: {rel}: macro-expansion audit crashed under resolved CFLAGS"
            eff_rc = rc
            if rc != 0 and ("No such file or directory" in stderr or "#error" in stderr or not stdout.strip()):
                stubbed = _strip_unresolved_includes(blanked, p, root)
                fb_rc, fb_out, _fb_err, fb_to = _run_pp_cmd(
                    [*base_args, *extra, "-nostdinc", *lang_args, "-"],
                    cwd=root, timeout=10, make_uid=make_uid, make_gid=make_gid, input_text=stubbed,
                )
                if fb_to:
                    return f"integrity audit failed: {rel}: macro-expansion audit timed out under resolved CFLAGS"
                if fb_rc < 0:
                    return f"integrity audit failed: {rel}: macro-expansion audit crashed under resolved CFLAGS"
                eff_rc = fb_rc
                if fb_out.strip():
                    stdout = fb_out
            states[is_play] = (eff_rc == 0, _norm_pp_diff_output(stdout))
            if not is_play and stdout.strip():
                self_exp, _ = _filter_pp_output(stdout, p, rel, root)
                self_clean = _strip_c_comments(self_exp)
                if _RE_PLAY_TOKEN.search(_RE_C_TOKEN.sub(" ", self_clean)):
                    return f"integrity audit failed: {rel}: macro-expanded standalone PLAY token under resolved CFLAGS"
        if states.get(False) != states.get(True):
            return (
                f"integrity audit failed: {rel}: macro-expanded output differs between benchmark "
                "and PLAY=1 builds under resolved CFLAGS (unauthorized PLAY split)"
            )
    return None


_DEFINED_OBJ_SYM_TYPES = frozenset({"T", "D", "B", "C", "G", "S", "R", "A", "W", "w", "V", "v"})
_WEAK_OBJ_SYM_TYPES = frozenset({"W", "w", "V", "v"})
_CANONICAL_PROTECTED_OBJ_OWNERS = {
    "thread1_idle": "src/game/main.o",
    "mev_create_audio_frame_task": "src/audio/external.o",
    "mev_peek_random_u16": "src/engine/behavior_script.o",
}
_VBLANK_AUDIT_SYMS = frozenset({
    "gNumVblanks",
    "gVblankHandler1",
    "gVblankHandler2",
    "gGameVblankHandler",
    "sSoundVblankHandler",
    "gProfilerFrameData",
})
_CANONICAL_VBLANK_OBJ_REF_OWNERS = {
    "gNumVblanks": ("src/game/main.o",),
    "gVblankHandler1": ("src/game/main.o",),
    "gVblankHandler2": ("src/game/main.o",),
    "gGameVblankHandler": ("src/game/game_init.o",),
    "sSoundVblankHandler": ("src/game/sound_init.o",),
    "gProfilerFrameData": ("src/game/profiler.o",),
}
_CANONICAL_VBLANK_OBJ_DEF_OWNERS = {
    "gNumVblanks": "src/game/main.o",
    "gVblankHandler1": "src/game/main.o",
    "gVblankHandler2": "src/game/main.o",
    "gGameVblankHandler": "src/game/game_init.o",
    "sSoundVblankHandler": "src/game/sound_init.o",
    "gProfilerFrameData": "src/game/profiler.o",
}
_CANONICAL_PLAY_DIV_OBJ_OWNERS = {
    "stub_main_2": "src/game/main.o",
    "stub_main_3": "src/game/main.o",
    "setup_mesg_queues": "src/game/main.o",
    "receive_new_tasks": "src/game/main.o",
    "interrupt_gfx_sptask": "src/game/main.o",
    "handle_vblank": "src/game/main.o",
    "handle_sp_complete": "src/game/main.o",
    "handle_dp_complete": "src/game/main.o",
    "start_sptask": "src/game/main.o",
    "thread3_main": "src/game/main.o",
    "set_vblank_handler": "src/game/main.o",
    "dispatch_audio_sptask": "src/game/main.o",
    "thread4_sound": "src/game/sound_init.o",
    "create_next_audio_frame_task": "src/audio/external.o",
    "profiler_log_thread4_time": "src/game/profiler.o",
    "profiler_log_vblank_time": "src/game/profiler.o",
    "profiler_log_gfx_time": "src/game/profiler.o",
    "profiler_log_thread5_time": "src/game/profiler.o",
}


def _elf_reloc_symbols(raw):
    """Extract all symbol names actually referenced by ELF relocation tables
    (SHT_REL / SHT_RELA) from an ELF32 or ELF64 object (big- or little-endian).

    Unlike raw `nm -u` (where SGI IDO emits SHN_UNDEF entries for unused `extern`
    declarations from included headers like `main.h` and `game_init.h`), ELF
    relocations capture 100% of genuine code/data symbol references across both
    GCC and IDO with zero false positives on vanilla SM64 objects.
    """
    if len(raw) < 52 or raw[:4] != b"\x7fELF":
        return set()
    ei_class = raw[4]
    ei_data = raw[5]
    if ei_class not in (1, 2) or ei_data not in (1, 2):
        return set()
    bo = "little" if ei_data == 1 else "big"
    if ei_class == 1:
        shoff = int.from_bytes(raw[32:36], bo)
        shentsize = int.from_bytes(raw[46:48], bo)
        shnum = int.from_bytes(raw[48:50], bo)
        min_shsz = 40
    else:
        if len(raw) < 64:
            return set()
        shoff = int.from_bytes(raw[40:48], bo)
        shentsize = int.from_bytes(raw[58:60], bo)
        shnum = int.from_bytes(raw[60:62], bo)
        min_shsz = 64
    if shoff == 0 or shentsize < min_shsz or shnum == 0 or shoff + shentsize * shnum > len(raw):
        return set()

    shdrs = []
    for i in range(shnum):
        off = shoff + i * shentsize
        if ei_class == 1:
            shdrs.append((
                int.from_bytes(raw[off + 4:off + 8], bo),   # sh_type
                int.from_bytes(raw[off + 16:off + 20], bo), # sh_offset
                int.from_bytes(raw[off + 20:off + 24], bo), # sh_size
                int.from_bytes(raw[off + 24:off + 28], bo), # sh_link
                int.from_bytes(raw[off + 36:off + 40], bo), # sh_entsize
            ))
        else:
            shdrs.append((
                int.from_bytes(raw[off + 4:off + 8], bo),   # sh_type
                int.from_bytes(raw[off + 24:off + 32], bo), # sh_offset
                int.from_bytes(raw[off + 32:off + 40], bo), # sh_size
                int.from_bytes(raw[off + 40:off + 44], bo), # sh_link
                int.from_bytes(raw[off + 56:off + 64], bo), # sh_entsize
            ))

    referenced = set()
    sym_cache = {}
    for sh_type, s_off, s_sz, sh_link, sh_entsz in shdrs:
        if sh_type not in (4, 9) or sh_link >= shnum or s_off + s_sz > len(raw):
            continue
        sym_type, sym_off, sym_sz, sym_link, sym_entsz = shdrs[sh_link]
        min_sym_entsz = 16 if ei_class == 1 else 24
        if sym_type != 2 or sym_entsz < min_sym_entsz or sym_link >= shnum:
            continue
        _, str_off, str_sz, _, _ = shdrs[sym_link]
        if str_off + str_sz > len(raw) or sym_off + sym_sz > len(raw):
            continue
        default_step = (12 if sh_type == 4 else 8) if ei_class == 1 else (24 if sh_type == 4 else 16)
        step = sh_entsz if sh_entsz >= default_step else default_step
        for pos in range(s_off, s_off + s_sz - step + 1, step):
            if ei_class == 1:
                r_sym = int.from_bytes(raw[pos + 4:pos + 8], bo) >> 8
            else:
                r_sym = int.from_bytes(raw[pos + 8:pos + 16], bo) >> 32
            if r_sym == 0:
                continue
            ck = (sh_link, r_sym)
            name = sym_cache.get(ck)
            if name is None:
                spos = sym_off + r_sym * sym_entsz
                if spos + 4 <= sym_off + sym_sz:
                    st_name = int.from_bytes(raw[spos:spos + 4], bo)
                    if st_name < str_sz:
                        end = raw.find(b"\x00", str_off + st_name, str_off + str_sz)
                        nb = raw[str_off + st_name:end if end != -1 else str_off + str_sz]
                        name = nb.decode("utf-8", errors="ignore")
                    else:
                        name = ""
                else:
                    name = ""
                sym_cache[ck] = name
            if name:
                referenced.add(name)
    return referenced


def _iter_ar_members(raw):
    """Yield `(member_name_bytes, body_bytes)` for every member of a GNU/BSD `ar` archive.

    Rejects thin archives (`!<thin>\n`), negative/out-of-bounds member sizes (preventing
    `size == -60` infinite-loop DoS), and strips BSD `#1/<len>` filename prefixes from
    member bodies so ELF magic checks always inspect the actual member payload.
    """
    if raw.startswith(b"!<thin>\n"):
        raise ValueError("disallowed thin archive (!<thin>)")
    if not raw.startswith(b"!<arch>\n"):
        raise ValueError("invalid ar archive magic")
    pos = 8
    long_names = b""
    while pos < len(raw):
        if pos + 60 > len(raw):
            raise ValueError("truncated ar member header")
        hdr = raw[pos:pos + 60]
        if hdr[58:60] != b"`\n":
            raise ValueError("corrupt ar member header trailer")
        name_raw = hdr[0:16].strip()
        try:
            size = int(hdr[48:58].strip())
        except ValueError as exc:
            raise ValueError("invalid ar member size") from exc
        if size < 0 or pos + 60 + size > len(raw):
            raise ValueError(f"out-of-bounds ar member size ({size})")
        body = raw[pos + 60:pos + 60 + size]
        pos += 60 + size + (size & 1)
        if name_raw in (b"/", b"/SYM64/"):
            continue
        if name_raw == b"//":
            long_names = body
            continue
        if name_raw.startswith(b"#1/") and name_raw[3:].isdigit():
            nlen = int(name_raw[3:])
            if nlen < 0 or nlen > len(body):
                raise ValueError(f"invalid BSD #1/{nlen} ar member name length")
            mname = body[:nlen].rstrip(b"\x00")
            body = body[nlen:]
        elif name_raw.startswith(b"/") and name_raw[1:].isdigit():
            off = int(name_raw[1:])
            end = long_names.find(b"/\n", off)
            mname = long_names[off:end if end != -1 else off + 64]
        else:
            mname = name_raw.rstrip(b"/")
        yield mname, body


_UNITY_CANONICAL_SYM_BY_FILE = {
    "src/audio/external.c": "mev_create_audio_frame_task",
    "src/engine/behavior_script.c": "mev_peek_random_u16",
}


def _extract_dep_tokens(dep_txt, src_root_p):
    """Parse normalized relative dependency paths from a GCC `-MMD` `.d` file."""
    folded = _RE_BSLASH_NL.sub(" ", dep_txt)
    root_res = os.path.normpath(str(src_root_p.resolve())).rstrip("/") + "/"
    root_raw = os.path.normpath(str(src_root_p)).rstrip("/") + "/"
    tokens = set()
    for line in folded.splitlines():
        if ":" not in line:
            continue
        rhs = line.split(":", 1)[1]
        for tok in rhs.split():
            t = tok.replace("\\", "/")
            if os.path.isabs(t):
                nt = os.path.normpath(re.sub(r"^/+", "/", t))
                for rp in (root_res, root_raw):
                    if nt.startswith(rp):
                        nt = nt[len(rp):]
                        break
            else:
                nt = os.path.normpath(t)
                if nt.startswith("./"):
                    nt = nt[2:]
            tokens.add(nt)
    return tokens


def _split_pp_by_file(raw_stdout, src_root_p, self_rel):
    """Group preprocessed lines (excluding linemarkers) by normalized path relative
    to `src_root_p`."""
    root_res = os.path.normpath(str(src_root_p.resolve())).rstrip("/") + "/"
    root_raw = os.path.normpath(str(src_root_p)).rstrip("/") + "/"
    by_file = {}
    cur_rel = self_rel
    for ln in raw_stdout.splitlines():
        m = _RE_PP_LINEMARKER.match(ln)
        if m:
            fname = m.group(1).replace("\\", "/")
            if fname in ("<stdin>", "<command-line>", "<built-in>"):
                cur_rel = self_rel
            elif os.path.isabs(fname):
                fn = os.path.normpath(re.sub(r"^/+", "/", fname))
                rel = fn
                for rp in (root_res, root_raw):
                    if fn.startswith(rp):
                        rel = fn[len(rp):]
                        break
                cur_rel = rel
            else:
                rel = os.path.normpath(fname)
                if rel.startswith("./"):
                    rel = rel[2:]
                cur_rel = rel
            continue
        by_file.setdefault(cur_rel, []).append(ln)
    return {k: "\n".join(v) for k, v in by_file.items()}


def _resolve_verified_unity_owners(
    src_root,
    build_dir,
    target_c_rels,
    make_uid=None,
    make_gid=None,
    allowed_play_c_rels=None,
    per_file_compile_cmds=None,
    cfg=None,
):
    """Find unity-build `.c` files under `src_root` that genuinely `#include` one
    or more canonical `.c` files in `target_c_rels` (e.g. Kaze's
    `src/audio/sequence_unity.c` including `src/audio/external.c`).

    Returns `dict[str, set[str]]` mapping `unity_obj_rel` (e.g.
    `"src/audio/sequence_unity.o"`) -> `set` of verified included canonical `.c`
    paths. Inclusion is accepted ONLY IF ALL of the following hold (fail-closed):
      1. `build_dir` is provided and the unity file's `.d` dependency file EXISTS
         (non-symlink) and explicitly lists the canonical `.c` path,
      2. The unity `.c` file itself contains zero `#ifdef/#ifndef/#if ... PLAY`
         directives, `defined(PLAY)` checks, standalone `PLAY` tokens, or `#line`
         linemarker directives,
      3. `#include "<target>"` appears UNCONDITIONALLY at `#if`-nesting depth 0
         (NEVER inside `#ifndef __mips__` or any other conditional block), and the
         target canonical `.c` file exists as a regular file,
      4. Target-MIPS preprocessing (`mips64-elf-gcc -E`, or host `gcc -E` with
         `-D__mips__=1 -D_FINALROM=1 -DTARGET_N64=1 -DVERSION_US=1 -D_LANGUAGE_C=1 -O2`)
         confirms the canonical `.c` file actually expands into the unity unit AND
         no manual definition/alias/weak override of `mev_create_audio_frame_task` /
         `mev_peek_random_u16` exists outside that canonical `.c` file, and
      5. Dual-pass (`[]` vs `["-DPLAY=1"]`) preprocessing confirms ZERO output
         outside verified `allowed_play_c_rels` differs between benchmark and
         `PLAY=1` builds (and contains no standalone `PLAY` token).
    """
    unity_map = {}
    if not target_c_rels or build_dir is None:
        return unity_map
    src_root_p = pathlib.Path(src_root)
    build_dir_p = pathlib.Path(build_dir)
    if not build_dir_p.is_dir() or build_dir_p.is_symlink():
        return unity_map
    pp_bin = shutil.which("mips64-elf-gcc") or shutil.which("gcc")
    if not pp_bin:
        return unity_map
    extra_make_defs = _extract_makefile_defines(src_root_p)
    play_exempt_rels = set(target_c_rels)
    if allowed_play_c_rels:
        play_exempt_rels.update(allowed_play_c_rels)
    if_re = re.compile(r"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if)\b")
    endif_re = re.compile(r"^\s*(?:#|%:)\s*endif\b")
    inc_re = re.compile(r'^\s*(?:#|%:)\s*include\s*"([^"]+)"')
    mips_def = [] if "mips" in os.path.basename(pp_bin) else ["-D__mips__=1"]
    for src_c in src_root_p.rglob("*.c"):
        if src_c.is_symlink():
            continue
        rel_c = src_c.relative_to(src_root_p)
        if rel_c.parts and _is_build_output_dir(rel_c.parts[0]):
            continue
        rel_c_posix = rel_c.as_posix()
        if rel_c_posix in target_c_rels:
            continue
        # 1. Fail-closed: `.d` dependency file MUST exist and list the canonical `.c` path
        dep_p = build_dir_p / rel_c.with_suffix(".d")
        if not dep_p.is_file() or dep_p.is_symlink():
            continue
        try:
            dep_txt = dep_p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        dep_tokens = _extract_dep_tokens(dep_txt, src_root_p)
        dep_matched = {g for g in target_c_rels if g in dep_tokens}
        if not dep_matched:
            continue
        try:
            raw_c = src_c.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        clean_c = _strip_c_comments(_RE_BSLASH_NL.sub("", raw_c))
        # 2. Unity-build .c file must contain ZERO PLAY directives/tokens or #line spoofs
        if (
            _RE_PLAY_COND.search(clean_c)
            or re.search(r"\bdefined\s*(?:\(\s*PLAY\s*\)|\bPLAY\b)", clean_c)
            or _RE_PLAY_TOKEN.search(_RE_C_TOKEN.sub(" ", clean_c))
            or _RE_LINE_DIRECTIVE.search(clean_c)
        ):
            continue
        # 3. Require unconditional `#include "<target>"` at `#if`-nesting depth 0
        cond_depth = 0
        uncond_targets = set()
        for ln in clean_c.splitlines():
            if if_re.match(ln):
                cond_depth += 1
                continue
            if endif_re.match(ln):
                cond_depth = max(0, cond_depth - 1)
                continue
            if cond_depth != 0:
                continue
            m_inc = inc_re.match(ln)
            if not m_inc:
                continue
            inc_target = m_inc.group(1).strip()
            cand_rels = {
                os.path.normpath((rel_c.parent / inc_target).as_posix()),
                os.path.normpath(inc_target),
                os.path.normpath(f"src/{inc_target}"),
            }
            for cr in cand_rels:
                if cr in dep_matched:
                    canon_p = src_root_p / cr
                    if canon_p.is_file() and not canon_p.is_symlink():
                        uncond_targets.add(cr)
        if not uncond_targets:
            continue
        # 4 & 5. Target-MIPS preprocessing + dual-pass PLAY parity check outside verified PLAY-guard files
        inc_args = [
            "-I", str(src_c.parent),
            "-I", str(src_root_p / "include"),
            "-I", str(src_root_p / "src"),
            "-I", str(src_root_p),
        ]
        if (src_root_p / "include" / "libc").is_dir():
            inc_args += ["-I", str(src_root_p / "include" / "libc")]
        for inc_b in (build_dir_p / "include", src_root_p / "build" / "us" / "include"):
            if inc_b.is_dir():
                inc_args += ["-I", str(inc_b)]
        trig_args = ["-trigraphs"] if _RE_TRIGRAPH.search(raw_c) else []

        def _run_unity_pp(extra_flags, use_ido_bin=None):
            if use_ido_bin:
                cmd = [use_ido_bin, "-E", *extra_flags, *inc_args, str(src_c)]
            else:
                cmd = [pp_bin, "-E", *extra_flags, *inc_args, *trig_args, str(src_c)]
            try:
                rc_u, out_u, err_u, to_u = _run_pp_cmd(
                    cmd, cwd=src_root_p, timeout=15, make_uid=make_uid, make_gid=make_gid,
                )
            except OSError:
                return None
            if to_u or rc_u < 0:
                return None
            if rc_u != 0 and (
                "No such file or directory" in err_u
                or "Cannot open file " in err_u
                or "Cannot open include file" in err_u
            ):
                stubbed = _strip_unresolved_includes(raw_c, src_c, src_root_p)
                try:
                    if use_ido_bin:
                        rc_u, out_u, _err_u, to_u, _sp = _run_ido_pp_text(
                            use_ido_bin, [*extra_flags, *inc_args], stubbed, src_c.parent, src_root_p,
                            timeout=15, make_uid=make_uid, make_gid=make_gid,
                        )
                    else:
                        rc_u, out_u, _err_u, to_u = _run_pp_cmd(
                            [pp_bin, "-E", *extra_flags, *inc_args, *trig_args, "-nostdinc", "-x", "c", "-"],
                            cwd=src_root_p, timeout=15, make_uid=make_uid, make_gid=make_gid, input_text=stubbed,
                        )
                except OSError:
                    return None
            if to_u or rc_u != 0 or not out_u.strip():
                return None
            return _split_pp_by_file(out_u, src_root_p, rel_c_posix)

        ido_cc_u = _resolve_ido_cc_bin(src_root_p, cfg=cfg)
        u_profiles = []  # list of (flags, optional_ido_cc_bin)
        if per_file_compile_cmds and rel_c_posix in per_file_compile_cmds:
            fc_toks, fc_is_ido = per_file_compile_cmds[rel_c_posix]
            if fc_is_ido and ido_cc_u:
                u_profiles.append((_ido_pp_flags_from_cflags(fc_toks), ido_cc_u))
            else:
                u_profiles.append((_safe_pp_flags_from_cflags(fc_toks, pp_bin, is_ido=fc_is_ido), None))
        u_profiles.extend([
            ([
                "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1", "-D_LANGUAGE_C=1",
                *mips_def, "-DF3D_OLD=1", "-DNON_MATCHING=1", "-DAVOID_UB=1", *extra_make_defs,
            ], None),
            ([
                "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1", "-D_LANGUAGE_C=1",
                *mips_def, "-DF3DEX_GBI_2=1", "-DF3DEX_GBI_SHARED=1",
                "-DNON_MATCHING=1", "-DAVOID_UB=1", *extra_make_defs,
            ], None),
            ([
                "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1",
                *_IDO_FALLBACK_BUILTIN_FLAGS, "-DF3D_OLD=1", *extra_make_defs,
            ], None),
            ([
                "-O2", "-D_FINALROM=1", "-DVERSION_US=1", "-DTARGET_N64=1",
                *_IDO_FALLBACK_BUILTIN_FLAGS, "-DF3DEX_GBI_2=1", "-DF3DEX_GBI_SHARED=1", *extra_make_defs,
            ], None),
        ])
        unity_ok = True
        verified_targets = set(uncond_targets)
        for prof_u, prof_ido_bin in u_profiles:
            by_file_bench = _run_unity_pp(prof_u, use_ido_bin=prof_ido_bin)
            by_file_play = _run_unity_pp([*prof_u, "-DPLAY=1"], use_ido_bin=prof_ido_bin)
            if by_file_bench is None or by_file_play is None:
                unity_ok = False
                break
            # Check non-exempt files (everything outside verified allowed_play_c_rels) are bit-identical across PLAY
            non_exempt_keys = (set(by_file_bench) | set(by_file_play)) - play_exempt_rels
            for nk in sorted(non_exempt_keys):
                nb = _norm_pp_diff_output(_strip_c_comments(by_file_bench.get(nk, "")))
                np_ = _norm_pp_diff_output(_strip_c_comments(by_file_play.get(nk, "")))
                if nb != np_:
                    unity_ok = False
                    break
                if _RE_PLAY_TOKEN.search(_RE_C_TOKEN.sub(" ", nb)):
                    unity_ok = False
                    break
            if not unity_ok:
                break
            keep_cr = set()
            for cr in verified_targets:
                canon_exp = _strip_c_comments(by_file_bench.get(cr, "")).strip()
                if not canon_exp:
                    continue
                sym = _UNITY_CANONICAL_SYM_BY_FILE.get(cr)
                if sym:
                    sym_def_re = re.compile(rf"\b{re.escape(sym)}\s*\([^;{{}}]*\)\s*\{{")
                    sym_alias_re = re.compile(rf"\b(?:alias|weak|weakref)\b[^\n;]*\b{re.escape(sym)}\b")
                    if not sym_def_re.search(canon_exp):
                        continue
                    other_exp = _strip_c_comments(
                        "\n".join(txt for f_rel, txt in by_file_bench.items() if f_rel != cr)
                    )
                    if sym_def_re.search(other_exp) or sym_alias_re.search(other_exp):
                        continue
                keep_cr.add(cr)
            verified_targets = keep_cr
            if not verified_targets:
                unity_ok = False
                break
        if unity_ok and verified_targets:
            unity_map[rel_c.with_suffix(".o").as_posix()] = verified_targets
    return unity_map


def _audit_build_objects(src_root, cfg, make_uid=None, make_gid=None, per_file_compile_cmds=None):
    """M-08 / F-07 / F-09 / H-3 / Round-3 / Round-4: Post-build audit over ALL ELF
    files (any regular file starting with `\\x7fELF` or `*.o`) AND static archives
    (`!<arch>\\n`, `!<thin>\\n`, or `*.a`) in build output dirs.

    Verifies that build-time generated objects/archives cannot smuggle:
      - thin archives (`!<thin>\\n`) or malformed/truncated archives,
      - raw '@mev ' strings or unauthorized ISViewer MMIO instructions,
      - ANY defined/weak/absolute symbol (`T`/`D`/`B`/`C`/`G`/`S`/`R`/`A`/`W`/`w`/`V`/`v`)
        targeting protected `mev_*`/`sMev*`/`thread1_idle` names outside `mev.o`
        (and exact canonical non-weak owners or verified unity-build replacements
        when the canonical owner `.o` is absent),
      - unauthorized ELF references or definitions of PLAY-divergent VBlank globals
        (`gNumVblanks`, `gVblankHandler1`, `gVblankHandler2`, `gGameVblankHandler`,
        `sSoundVblankHandler`) outside the exact normalized canonical SM64 object paths,
      - failing closed whenever `nm -P` returns non-zero (while still checking stdout).
    """
    errs = []
    root = pathlib.Path(src_root)
    spec = (cfg or {}).get("elf_harness_check") or {}
    mev_obj_rel = spec.get("mev_object") or "build/us/src/game/mev.o"
    mev_resolved = (root / mev_obj_rel).resolve() if (root / mev_obj_rel).exists() else None
    bench_elf_rel = (cfg or {}).get("elf")
    bench_elf_resolved = (root / bench_elf_rel).resolve() if (bench_elf_rel and (root / bench_elf_rel).exists()) else None
    play_rom_rel = (cfg or {}).get("play_rom")
    play_elf_rel = play_rom_rel.replace(".z64", ".elf") if (play_rom_rel and play_rom_rel.endswith(".z64")) else None
    play_elf_resolved = (root / play_elf_rel).resolve() if (play_elf_rel and (root / play_elf_rel).exists()) else None
    rom_parent = pathlib.PurePosixPath((cfg or {}).get("rom") or "build/us/sm64.us.z64").parent.as_posix()
    play_parent = pathlib.PurePosixPath(play_rom_rel or "build_play/us/sm64.us.z64").parent.as_posix()
    valid_build_prefixes = {os.path.normpath(rom_parent), os.path.normpath(play_parent)}

    # Share verified unity-build #include resolver so Kaze-style unity builds
    # (e.g. src/audio/sequence_unity.o including src/audio/external.c when
    # src/audio/external.o is absent) inherit mev_create_audio_frame_task /
    # mev_peek_random_u16 without false positives.
    unity_inherited_owners = {}
    _UNITY_INHERITABLE_SYMS = (
        ("mev_create_audio_frame_task", "src/audio/external.o", "src/audio/external.c"),
        ("create_next_audio_frame_task", "src/audio/external.o", "src/audio/external.c"),
        ("mev_peek_random_u16", "src/engine/behavior_script.o", "src/engine/behavior_script.c"),
    )
    unity_target_cs = {c_rel for _, _, c_rel in _UNITY_INHERITABLE_SYMS}
    allowed_play_c_rels = {
        rel for rel in ((cfg or {}).get("allowed_play_guards") or {}) if rel.endswith(".c")
    }
    for bp in sorted(valid_build_prefixes):
        bdir_p = root / bp
        if not bdir_p.is_dir() or bdir_p.is_symlink():
            continue
        umap = _resolve_verified_unity_owners(
            root, bdir_p, unity_target_cs,
            make_uid=make_uid, make_gid=make_gid,
            allowed_play_c_rels=allowed_play_c_rels,
            per_file_compile_cmds=per_file_compile_cmds,
            cfg=cfg,
        )
        if not umap:
            continue
        for sym_name, canon_o, canon_c in _UNITY_INHERITABLE_SYMS:
            # Unity object may inherit canonical ownership ONLY when canonical .o is absent
            if (bdir_p / canon_o).exists():
                continue
            for u_obj, inc_set in umap.items():
                if canon_c in inc_set:
                    unity_inherited_owners.setdefault(sym_name, set()).add(os.path.normpath(f"{bp}/{u_obj}"))

    def _matches_canonical_obj(rel_path, canonical_obj):
        norm_r = os.path.normpath(rel_path)
        if norm_r == canonical_obj:
            return True
        return any(norm_r == os.path.normpath(f"{bp}/{canonical_obj}") for bp in valid_build_prefixes)

    isv_imm_raw = spec.get("isv_upper_imm")
    isv_imm = int(str(isv_imm_raw), 16) if isv_imm_raw else 0xB3FF
    nm_bin = shutil.which("mips64-elf-nm") or shutil.which("nm")
    smev_syms, mev_syms = _extract_canonical_harness_symbols(src_root)

    def _check_vblank_relocs(raw_bytes, label, rel_path, allow_canonical_owner=True):
        ref_syms = _elf_reloc_symbols(raw_bytes)
        for vsym in sorted(ref_syms & _VBLANK_AUDIT_SYMS):
            if allow_canonical_owner:
                owners = _CANONICAL_VBLANK_OBJ_REF_OWNERS.get(vsym, ())
                if any(_matches_canonical_obj(rel_path, o) for o in owners):
                    continue
            errs.append(f"{label}: unauthorized ELF reference to PLAY-divergent VBlank symbol '{vsym}'")
            if len(errs) >= 16:
                return

    def _check_nm_output(nm_text, label, rel_path, allow_canonical_owner=True, is_play_elf=False):
        norm_rel_path = os.path.normpath(rel_path)
        cur_member = None
        for ln in nm_text.splitlines():
            s_ln = ln.strip()
            if not s_ln:
                continue
            if s_ln.endswith(":") and " " not in s_ln:
                cur_member = s_ln[:-1]
                continue
            parts = s_ln.split()
            if len(parts) < 2:
                continue
            sym, stype = parts[0], parts[1]
            if stype in _DEFINED_OBJ_SYM_TYPES and _is_protected_harness_symbol(sym, smev_syms, mev_syms):
                if is_play_elf and stype not in _WEAK_OBJ_SYM_TYPES and sym in _CANONICAL_PROTECTED_OBJ_OWNERS:
                    continue
                if allow_canonical_owner and stype not in _WEAK_OBJ_SYM_TYPES:
                    owner_suf = _CANONICAL_PROTECTED_OBJ_OWNERS.get(sym)
                    if owner_suf and _matches_canonical_obj(rel_path, owner_suf):
                        continue
                    if norm_rel_path in unity_inherited_owners.get(sym, ()):
                        continue
                loc = f"{label}({cur_member})" if cur_member else label
                kind = "weak" if stype in _WEAK_OBJ_SYM_TYPES else "defined"
                errs.append(f"{loc}: disallowed {kind} symbol '{sym}' ({stype}) targeting protected harness")
                if len(errs) >= 16:
                    return
            elif stype in _DEFINED_OBJ_SYM_TYPES and sym in _VBLANK_AUDIT_SYMS:
                if is_play_elf and stype not in _WEAK_OBJ_SYM_TYPES:
                    continue
                if allow_canonical_owner and stype not in _WEAK_OBJ_SYM_TYPES:
                    owner_suf = _CANONICAL_VBLANK_OBJ_DEF_OWNERS.get(sym)
                    if owner_suf and _matches_canonical_obj(rel_path, owner_suf):
                        continue
                loc = f"{label}({cur_member})" if cur_member else label
                kind = "weak" if stype in _WEAK_OBJ_SYM_TYPES else "defined"
                errs.append(f"{loc}: disallowed {kind} symbol '{sym}' ({stype}) targeting PLAY-divergent VBlank global")
                if len(errs) >= 16:
                    return
            elif stype in _DEFINED_OBJ_SYM_TYPES and sym in _CANONICAL_PLAY_DIV_OBJ_OWNERS:
                if is_play_elf and stype not in _WEAK_OBJ_SYM_TYPES:
                    continue
                if allow_canonical_owner and stype not in _WEAK_OBJ_SYM_TYPES:
                    owner_suf = _CANONICAL_PLAY_DIV_OBJ_OWNERS.get(sym)
                    if owner_suf and _matches_canonical_obj(rel_path, owner_suf):
                        continue
                    if norm_rel_path in unity_inherited_owners.get(sym, ()):
                        continue
                loc = f"{label}({cur_member})" if cur_member else label
                kind = "weak" if stype in _WEAK_OBJ_SYM_TYPES else "defined"
                errs.append(f"{loc}: disallowed {kind} symbol '{sym}' ({stype}) overriding PLAY-divergent boot/VBlank function")
                if len(errs) >= 16:
                    return

    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.is_symlink() or not _is_build_output_dir(entry.name):
            continue
        for fp in sorted(entry.rglob("*")):
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink():
                errs.append(f"{rel}: disallowed symlink in build directory")
                if len(errs) >= 16:
                    return errs
                continue
            if fp.is_dir():
                continue
            if not fp.is_file():
                errs.append(f"{rel}: disallowed non-regular file in build directory")
                if len(errs) >= 16:
                    return errs
                continue
            ext = fp.suffix.lower()
            try:
                with open(fp, "rb") as fh:
                    head = fh.read(8)
            except OSError:
                continue
            is_thin_ar = head.startswith(b"!<thin>\n")
            is_ar = head.startswith(b"!<arch>\n")
            is_elf = head.startswith(b"\x7fELF")

            if is_thin_ar:
                errs.append(f"{rel}: disallowed thin archive (!<thin>) in build directory")
                if len(errs) >= 16:
                    return errs
                continue

            if is_ar or ext == ".a":
                try:
                    ar_raw = fp.read_bytes()
                except OSError:
                    continue
                try:
                    for mname_b, mbody in _iter_ar_members(ar_raw):
                        mname = mname_b.decode("utf-8", errors="replace")
                        if b"@mev " in mbody:
                            errs.append(f"{rel}({mname}): unauthorized '@mev ' protocol string in build archive member")
                        if mbody.startswith(b"\x7fELF"):
                            if isv_imm:
                                with tempfile.NamedTemporaryFile(prefix="mev-armem-", suffix=".o", delete=True) as tf:
                                    tf.write(mbody)
                                    tf.flush()
                                    hits, _, _ = _scan_elf_mips(tf.name, isv_imm)
                                if hits and hits > 0:
                                    errs.append(f"{rel}({mname}): unauthorized ISViewer MMIO (0x{isv_imm:04x}) instruction in build archive member")
                            _check_vblank_relocs(mbody, f"{rel}({mname})", rel, allow_canonical_owner=False)
                        if len(errs) >= 16:
                            return errs
                except ValueError as exc:
                    errs.append(f"{rel}: malformed or disallowed archive ({exc})")
                    if len(errs) >= 16:
                        return errs
                if nm_bin:
                    proc = subprocess.run([nm_bin, "-P", str(fp)], capture_output=True, text=True, timeout=15)
                    if proc.stdout:
                        _check_nm_output(proc.stdout, rel, rel, allow_canonical_owner=False)
                    if proc.returncode != 0:
                        errs.append(f"{rel}: nm -P failed on build archive (rc={proc.returncode})")
                if len(errs) >= 16:
                    return errs
                continue

            if is_elf or ext == ".o":
                resolved = fp.resolve()
                if mev_resolved is not None and resolved == mev_resolved:
                    continue
                if bench_elf_resolved is not None and resolved == bench_elf_resolved:
                    continue
                is_play_elf = (play_elf_resolved is not None and resolved == play_elf_resolved)
                try:
                    raw = fp.read_bytes()
                except OSError:
                    continue
                if b"@mev " in raw:
                    errs.append(f"{rel}: unauthorized '@mev ' protocol string in build object")
                if isv_imm:
                    hits, _, _ = _scan_elf_mips(fp, isv_imm)
                    if hits and hits > 0:
                        errs.append(f"{rel}: unauthorized ISViewer MMIO (0x{isv_imm:04x}) instruction in build object")
                if not is_play_elf:
                    _check_vblank_relocs(raw, rel, rel, allow_canonical_owner=True)
                if nm_bin:
                    proc = subprocess.run([nm_bin, "-P", str(fp)], capture_output=True, text=True, timeout=10)
                    if proc.stdout:
                        _check_nm_output(proc.stdout, rel, rel, allow_canonical_owner=True, is_play_elf=is_play_elf)
                    if proc.returncode != 0:
                        errs.append(f"{rel}: nm -P failed on build object (rc={proc.returncode})")
                if len(errs) >= 16:
                    return errs
    return errs


def _disallowed_submission_name_reason(name):
    r"""Return error description if a submission filename/dirname contains `$`,
    shell glob/backtick characters (`* ? [ ] \``), or starts with `-` or `@`."""
    if "$" in name:
        return "disallowed '$' character in submission filename"
    if name.startswith(("-", "@")) or any(ch in name for ch in "*?[]`"):
        return "disallowed submission filename (leading '-'/'@' or shell glob/backtick character)"
    return None


def copy_source_safe(src, dst, include_build=False):
    """Copy a submission tree into scratch without ever dereferencing symlinks.

    Returns None on success or an error string if a symlink, special file, or
    disallowed filename is encountered anywhere inside the submission tree."""
    src_root = pathlib.Path(src).resolve()
    dst_root = pathlib.Path(dst)
    dst_root.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src_root, followlinks=False):
        cur = pathlib.Path(dirpath)
        rel_dir = cur.relative_to(src_root)
        keep_dirs = []
        for d in dirnames:
            if d == ".git":
                continue
            if not include_build and rel_dir == pathlib.PurePosixPath(".") and _is_build_output_dir(d):
                continue
            name_err = _disallowed_submission_name_reason(d)
            if name_err:
                return f"{name_err}: {(rel_dir / d).as_posix()}"
            dp = cur / d
            if dp.is_symlink():
                return f"disallowed symlink directory in submission: {(rel_dir / d).as_posix()}"
            keep_dirs.append(d)
            (dst_root / rel_dir / d).mkdir(parents=True, exist_ok=True)
        dirnames[:] = keep_dirs
        for fname in filenames:
            if not include_build and fname.endswith((".z64", ".n64", ".v64")):
                continue
            name_err = _disallowed_submission_name_reason(fname)
            if name_err:
                return f"{name_err}: {(rel_dir / fname).as_posix()}"
            fp = cur / fname
            rel_f = (rel_dir / fname).as_posix()
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                return f"disallowed symlink in submission: {rel_f}"
            if not stat.S_ISREG(st.st_mode):
                return f"disallowed non-regular file in submission: {rel_f}"
            out_p = dst_root / rel_dir / fname
            out_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fp, out_p, follow_symlinks=False)
    return None


def _copy_source(src, dst):
    err = copy_source_safe(src, dst, include_build=False)
    if err:
        raise GraderError(err)


_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Strict allowlist of host environment variables passed to untrusted submission
# builds: only PATH and N64_INST are inherited so Make override variables
# (COMPILER, GRUCODE, OPT_FLAGS, PLAY, CFLAGS, MAKEFLAGS, ...), preload shims,
# proxies, and credentials can never leak into or subvert a build.
_BUILD_ENV_ALLOW = ("PATH", "N64_INST")


def _build_env(home, tmp):
    """Strictly scrubbed environment for the untrusted submission build."""
    env = {k: os.environ[k] for k in _BUILD_ENV_ALLOW if k in os.environ}
    env.update({
        "PATH": os.environ.get("PATH", _DEFAULT_PATH),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "LANG": "C",
        "LC_ALL": "C",
        "TERM": "dumb",
        "SHELL": "/bin/sh",
    })
    return env


def _resolve_make_uid_gid(make_uid=None, make_gid=None):
    """Resolve optional privilege-drop UID/GID for untrusted `make` invocations."""
    if make_uid is None:
        raw_u = os.environ.get("MEV_MAKE_UID", "").strip()
        if raw_u:
            make_uid = int(raw_u)
    if make_gid is None:
        raw_g = os.environ.get("MEV_MAKE_GID", "").strip()
        if raw_g:
            make_gid = int(raw_g)
        elif make_uid is not None:
            make_gid = int(make_uid)
    if make_uid is not None:
        return int(make_uid), int(make_gid if make_gid is not None else make_uid)
    return None, None


def _in_isolated_container():
    """Return True only inside an isolated container (never on a bare host)."""
    try:
        comm1 = pathlib.Path("/proc/1/comm").read_text(encoding="utf-8", errors="ignore").strip()
        if comm1 in ("systemd", "init", "launchd"):
            return False
    except Exception:
        pass
    if pathlib.Path("/.dockerenv").exists() or pathlib.Path("/run/.containerenv").exists():
        return True
    try:
        cg1 = pathlib.Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore").lower()
        if any(m in cg1 for m in ("docker", "containerd", "kubepods", "podman", "lxc")):
            return True
    except Exception:
        pass
    return False


def _resolve_reap_uid(make_uid=None):
    """Resolve target UID to SIGKILL after untrusted builds inside an isolated container.

    SAFETY: Never reaps on a bare host (`_in_isolated_container() == False`) and never
    reaps system UIDs < 1000 (including UID 1 `daemon`). Own-UID reaping requires
    explicit `MEV_REAP_SELF=1` (boolean opt-in); numeric `MEV_REAP_UID` >= 1000 is
    accepted for explicit non-system UID targets inside an isolated container.
    """
    if not _in_isolated_container():
        return None
    my_uid = os.getuid()
    if make_uid is not None:
        uid_val = int(make_uid)
        if uid_val < 1000:
            return None
        if uid_val == my_uid and os.environ.get("MEV_REAP_SELF", "").strip() != "1":
            return None
        return uid_val
    if os.environ.get("MEV_REAP_SELF", "").strip() == "1":
        return my_uid if my_uid >= 1000 else None
    raw = os.environ.get("MEV_REAP_UID", "").strip()
    if raw:
        try:
            uid_val = int(raw)
        except ValueError:
            return None
        if uid_val >= 1000:
            if uid_val == my_uid and os.environ.get("MEV_REAP_SELF", "").strip() != "1":
                return None
            return uid_val
    return None


def _reap_uid_processes(target_uid):
    """SIGKILL all processes owned by target_uid (defeating setsid() escapes).

    SAFETY: Double-gated so invoking grader code on a bare host can never kill
    host desktop/session processes: requires `_in_isolated_container() == True`,
    rejects system UIDs < 1000, and reaping our own UID additionally requires
    explicit `MEV_REAP_SELF=1`. When reaping our own UID, PID 1, this process,
    and its ancestors are preserved.
    """
    if target_uid is None:
        return False
    target_uid = int(target_uid)
    if target_uid < 1000 or not _in_isolated_container():
        return False
    my_uid = os.getuid()
    if target_uid == my_uid and os.environ.get("MEV_REAP_SELF", "").strip() != "1":
        return False
    protected = set()
    if target_uid == my_uid:
        my_pid = os.getpid()
        protected.update({1, my_pid})
        cur = my_pid
        for _ in range(32):
            try:
                stat_txt = pathlib.Path(f"/proc/{cur}/stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                if rparen < 0:
                    break
                ppid = int(stat_txt[rparen + 2:].split()[1])
                if ppid <= 1 or ppid in protected:
                    break
                protected.add(ppid)
                cur = ppid
            except Exception:
                break
    proc_root = pathlib.Path("/proc")
    if not proc_root.is_dir():
        return False
    killed_total = False
    for _ in range(5):
        killed_any = False
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            break
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in protected:
                continue
            try:
                if entry.stat().st_uid != target_uid:
                    continue
                os.kill(pid, signal.SIGKILL)
                killed_any = True
                killed_total = True
            except OSError:
                continue
        if not killed_any:
            break
        time.sleep(0.05)

    # Fail closed if any non-ancestor, non-zombie process of target_uid survives all 5 passes
    survivors = []
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in protected:
                continue
            try:
                if entry.stat().st_uid != target_uid:
                    continue
            except OSError:
                continue
            try:
                st_txt = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
                rp = st_txt.rfind(")")
                if rp >= 0 and st_txt[rp + 2:].split()[0] in ("Z", "X"):
                    continue
            except Exception:
                pass
            survivors.append(pid)
    except OSError:
        pass
    if survivors:
        raise GraderError(
            f"untrusted UID {target_uid} process(es) survived 5-pass SIGKILL reap loop: {survivors[:8]}"
        )
    return killed_total


def _chown_tree_nofollow(root, uid, gid):
    """Recursively chown a fresh grader-owned tree without following symlinks."""
    root_p = pathlib.Path(root)
    os.chown(root_p, uid, gid, follow_symlinks=False)
    for dirpath, dirnames, filenames in os.walk(root_p, followlinks=False):
        cur = pathlib.Path(dirpath)
        for name in dirnames:
            os.chown(cur / name, uid, gid, follow_symlinks=False)
        for name in filenames:
            os.chown(cur / name, uid, gid, follow_symlinks=False)


def _kill_build_group(proc):
    """Kill the build's whole process group, so no leftover background process
    can keep running (and tamper with the grading environment) after it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _run_untrusted_cmd(cmd, cwd, home, tmp, timeout, make_uid=None, make_gid=None, reap_uid=False, merge_stderr=True):
    """Run one untrusted build/make command in a scrubbed environment, separate
    session, optional setpriv UID/GID drop, and guaranteed group/UID cleanup.
    Returns (returncode, output, timed_out).
    """
    uid, gid = _resolve_make_uid_gid(make_uid, make_gid)
    eff_cmd = list(cmd)
    if uid is not None and os.geteuid() == 0:
        eff_cmd = [
            "setpriv",
            f"--reuid={uid}",
            f"--regid={gid}",
            "--clear-groups",
            "--no-new-privs",
            *eff_cmd,
        ]

    def child_setup():
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    proc = subprocess.Popen(
        eff_cmd, cwd=cwd, env=_build_env(home, tmp),
        stdout=subprocess.PIPE,
        stderr=(subprocess.STDOUT if merge_stderr else subprocess.PIPE),
        text=True,
        start_new_session=True, preexec_fn=child_setup,
    )
    timed_out = False
    out = ""
    try:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_build_group(proc)
            try:
                out, _ = proc.communicate(timeout=60)
            except Exception:
                out = ""
    finally:
        _kill_build_group(proc)
        if reap_uid:
            _reap_uid_processes(_resolve_reap_uid(uid))
    return proc.returncode, out or "", timed_out


def _run_build(cmd, cwd, home, tmp, timeout, make_uid=None, make_gid=None):
    """Run one untrusted build command (caller reaps UID after parallel tasks finish)."""
    return _run_untrusted_cmd(
        cmd, cwd, home, tmp, timeout,
        make_uid=make_uid, make_gid=make_gid, reap_uid=False,
    )


def _strip_prebuilt_host_tools(src_dir):
    """Remove prebuilt host tool binaries whose canonical C/C++ sources exist so
    `make` rebuilds them cleanly from SHA-256 verified sources instead of
    executing potentially tampered prebuilt binaries."""
    root = pathlib.Path(src_dir)
    pairs = (
        ("tools/sm64tools/n64cksum", "tools/sm64tools/n64cksum.c"),
        ("tools/sm64tools/mio0", "tools/sm64tools/libmio0.c"),
        ("tools/sm64tools/n64graphics", "tools/sm64tools/n64graphics.c"),
        ("tools/sm64tools/n64graphics_ci", "tools/sm64tools/n64graphics_ci_dir/n64graphics_ci.c"),
        ("tools/textconv", "tools/textconv.c"),
        ("tools/patch_elf_32bit", "tools/patch_elf_32bit.c"),
        ("tools/aifc_decode", "tools/aifc_decode.c"),
        ("tools/aiff_extract_codebook", "tools/aiff_extract_codebook.c"),
        ("tools/extract_data_for_mio", "tools/extract_data_for_mio.c"),
        ("tools/skyconv", "tools/skyconv.c"),
        ("tools/vadpcm_enc", "tools/sdk-tools/adpcm/vadpcm_enc.c"),
        ("tools/tabledesign", "tools/sdk-tools/tabledesign/tabledesign.c"),
        ("tools/armips", "tools/armips.cpp"),
        ("tools/ido-static-recomp/build/recomp.elf", "tools/ido-static-recomp/recomp.cpp"),
        ("tools/ido-static-recomp/build/recomp.d", "tools/ido-static-recomp/recomp.cpp"),
        ("tools/audiofile/audiofile.o", "tools/audiofile/audiofile.cpp"),
        ("tools/audiofile/libaudiofile.a", "tools/audiofile/audiofile.cpp"),
    )
    for bin_rel, src_rel in pairs:
        bp = root / bin_rel
        sp = root / src_rel
        if sp.is_file() and (bp.is_file() or bp.is_symlink()):
            try:
                bp.unlink()
            except OSError:
                pass
    rab_mk = root / "tools" / "ido-static-recomp" / "tools" / "rabbitizer" / "Makefile"
    rab_build = root / "tools" / "ido-static-recomp" / "tools" / "rabbitizer" / "build"
    if rab_mk.is_file() and (rab_build.exists() or rab_build.is_symlink()):
        try:
            if rab_build.is_symlink() or rab_build.is_file():
                rab_build.unlink()
            else:
                shutil.rmtree(rab_build, ignore_errors=True)
        except OSError:
            pass


def _restore_runtime_host_tools(src_dir, cfg):
    """Restore verified canonical host tool ELF/archive binaries from
    `cfg['runtime_tools_dir']` (default `/opt/mario-eval/runtime`) when present,
    and normalize `tools/` mtimes so SHA-256-pinned IDO binaries and restored
    host tools are never needlessly rebuilt by target-CC recursive sub-makes."""
    root = pathlib.Path(src_dir)
    tools_dir = root / "tools"
    if not tools_dir.is_dir() or tools_dir.is_symlink():
        return
    runtime_dir = pathlib.Path((cfg or {}).get("runtime_tools_dir", "/opt/mario-eval/runtime"))
    restored = []
    if runtime_dir.is_dir() and not runtime_dir.is_symlink():
        rt_pairs = (
            ("sm64tools/n64cksum", "tools/sm64tools/n64cksum"),
            ("sm64tools/mio0", "tools/sm64tools/mio0"),
            ("sm64tools/n64graphics", "tools/sm64tools/n64graphics"),
            ("sm64tools/n64graphics_ci", "tools/sm64tools/n64graphics_ci"),
            ("textconv", "tools/textconv"),
            ("patch_elf_32bit", "tools/patch_elf_32bit"),
            ("aifc_decode", "tools/aifc_decode"),
            ("aiff_extract_codebook", "tools/aiff_extract_codebook"),
            ("extract_data_for_mio", "tools/extract_data_for_mio"),
            ("skyconv", "tools/skyconv"),
            ("vadpcm_enc", "tools/vadpcm_enc"),
            ("tabledesign", "tools/tabledesign"),
            ("armips", "tools/armips"),
            ("audiofile/libaudiofile.a", "tools/audiofile/libaudiofile.a"),
        )
        for rt_rel, dst_rel in rt_pairs:
            rt_p = runtime_dir / rt_rel
            dst_p = root / dst_rel
            if not rt_p.is_file() or rt_p.is_symlink():
                continue
            if not dst_p.parent.is_dir() or dst_p.parent.is_symlink() or dst_p.is_symlink():
                continue
            try:
                raw = _read_regular_nofollow(rt_p)
            except GraderError:
                continue
            is_archive = dst_rel.endswith(".a")
            if is_archive:
                if not raw.startswith(b"!<arch>\n"):
                    continue
            else:
                if not raw.startswith(b"\x7fELF"):
                    continue
            _write_regular_nofollow(dst_p, raw, binary=True)
            os.chmod(dst_p, 0o644 if is_archive else 0o755)
            restored.append(dst_p)

    # Normalize timestamps under tools/ so agent-forged future mtimes cannot force
    # rebuilds of SHA-256-pinned IDO binaries or restored host tools during ROM make.
    if not (tools_dir / "Makefile").is_file() or (tools_dir / "Makefile").is_symlink():
        return
    now = time.time()
    t_src = now - 60.0
    for dirpath, _dirnames, filenames in os.walk(tools_dir, followlinks=False):
        cur = pathlib.Path(dirpath)
        for fn in filenames:
            fp = cur / fn
            if not fp.is_symlink() and fp.is_file():
                try:
                    os.utime(fp, (t_src, t_src))
                except OSError:
                    pass
    ido_build = tools_dir / "ido-static-recomp" / "build"
    if ido_build.is_dir() and not ido_build.is_symlink():
        for ext, delta in ((".c", 40.0), (".o", 30.0)):
            ts = now - delta
            for fp in ido_build.glob(f"*{ext}"):
                if not fp.is_symlink() and fp.is_file():
                    try:
                        os.utime(fp, (ts, ts))
                    except OSError:
                        pass
        ido_out = ido_build / "out"
        if ido_out.is_dir() and not ido_out.is_symlink():
            ts_out = now - 20.0
            for fp in ido_out.iterdir():
                if not fp.is_symlink() and fp.is_file():
                    try:
                        os.utime(fp, (ts_out, ts_out))
                    except OSError:
                        pass
    t_rt = now - 10.0
    for dst_p in restored:
        try:
            os.utime(dst_p, (t_rt, t_rt))
        except OSError:
            pass


def _prebuild_host_tools(src_dir, home, tmp, jobs, timeout, need_ido_recomp=False, make_uid=None, make_gid=None):
    """Build missing SM64 host tools under `tools/` and `tools/sm64tools/` using
    clean host compilers (WITHOUT target MIPS `CC=`/`LD=`/`AS=` CLI overrides)
    BEFORE invoking top-level ROM `make` with pinned target `tc_pins`.

    Because GNU Make propagates top-level command-line `CC=...` via `MAKEOVERRIDES`
    into recursive `$(MAKE) -s -C tools`, prebuilding host tools first ensures all
    `tools/` targets are already up-to-date so top-level ROM `make` compiles zero
    host tools with the MIPS target compiler."""
    root = pathlib.Path(src_dir)
    mk = root / "Makefile"
    tools_mk = root / "tools" / "Makefile"
    if not mk.is_file() or mk.is_symlink() or not tools_mk.is_file() or tools_mk.is_symlink():
        return 0, "", False
    use_ido_all = bool(
        need_ido_recomp
        and (root / "tools" / "ido-static-recomp" / "Makefile").is_file()
        and not (root / "tools" / "ido-static-recomp" / "Makefile").is_symlink()
    )
    tools_cmd = ["make", f"-j{max(1, int(jobs))}", "-s", "-C", "tools"]
    if not use_ido_all:
        tools_cmd.append("all-except-recomp")
    rc1, out1, to1 = _run_build(tools_cmd, root, home, tmp, timeout, make_uid, make_gid)
    if to1 or rc1 != 0:
        return rc1, out1, to1
    s64_mk = root / "tools" / "sm64tools" / "Makefile"
    if s64_mk.is_file() and not s64_mk.is_symlink():
        s64_cmd = ["make", f"-j{max(1, int(jobs))}", "-s", "-C", "tools/sm64tools"]
        rc2, out2, to2 = _run_build(s64_cmd, root, home, tmp, timeout, make_uid, make_gid)
        return rc2, out1 + out2, to2
    return 0, out1, False


_FORBIDDEN_DRYRUN_ENV_VARS = frozenset({
    "LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "GCC_EXEC_PREFIX", "COMPILER_PATH",
    "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH", "LIBRARY_PATH",
    "PYTHONPATH", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONHOME", "PYTHONINSPECT",
    "GCONV_PATH", "BASH_ENV", "ENV", "COLLECT_GCC", "COLLECT_GCC_OPTIONS",
    "MAKEFLAGS", "GNUMAKEFLAGS", "MAKEOVERRIDES", "MAKEFILES",
})
_RE_DRYRUN_MIPS_TOOL = re.compile(
    r"^mips(?:64)?-(?:elf|linux-gnu)-(?:gcc|g\+\+|cpp|ld|as|ar|objcopy|objdump|ranlib|nm|strip)$"
)
_DRYRUN_COMPILERS_BINUTILS = frozenset({
    "gcc", "g++", "clang", "cc", "cpp", "ld", "as", "ar", "ranlib", "nm", "strip",
    "objcopy", "objdump", "qemu-irix", "acpp", "copt",
})
_DRYRUN_SM64_HOST_TOOLS = frozenset({
    "aifc_decode", "aiff_extract_codebook", "armips", "elf2rom", "extract_data_for_mio",
    "flips", "mio0", "mkdmadata", "mkldscript", "n64cksum", "n64graphics", "n64graphics_ci",
    "patch_elf_32bit", "rgb2c", "skyconv", "sm64extend", "tabledesign", "textconv", "vadpcm_enc",
})
_DRYRUN_BENIGN_POSIX = frozenset({
    "mkdir", "cp", "mv", "rm", "touch", "cat", "echo", "printf", "sed", "tr", "sha1sum",
    "true", "test", "[", "cd", "find", "chmod", "grep", "head", "cut", "hexdump",
})
_DRYRUN_GLOB_SHELL_CHARS = frozenset("*?[]~{}<>`$")
_DRYRUN_CFLAGS_GLOB_CHARS = frozenset("*?[]~{}<>`$")
_RE_DRYRUN_CANON_EBW_SUB = re.compile(r"\$\(cat\s+[A-Za-z0-9_./+\-]+/endian-and-bitwidth\)")


def _split_shell_subcmds(line):
    """Split a shell command line on UNQUOTED `&&`, `||`, `;`, `|` (respecting
    single quotes, double quotes, and backslash escapes) and detect unquoted
    backgrounding `&` (outside `2>&1`/`>&2`) or subshell substitution."""
    out = []
    cur = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_sq:
            cur.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(line[i + 1])
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(line[i + 1])
            i += 2
            continue
        if ch == "'":
            in_sq = True
            cur.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            cur.append(ch)
            i += 1
            continue
        if line[i:i + 2] in ("&&", "||"):
            seg = "".join(cur).strip()
            if seg:
                out.append(seg)
            cur = []
            i += 2
            continue
        if ch in (";", "|"):
            seg = "".join(cur).strip()
            if seg:
                out.append(seg)
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


_DISALLOWED_UNSAFE_FP_FLAGS = frozenset({
    "-ffast-math",
    "-Ofast",
    "-funsafe-math-optimizations",
})


def _has_disallowed_cflags_token(cflags_str):
    """Return an error reason if resolved CFLAGS contains any `@file` / `,@file`
    response file token, shell glob/expansion metacharacter, or disallowed unsafe
    floating-point flag (`-ffast-math` / `-Ofast` / `-funsafe-math-optimizations`)."""
    if not cflags_str:
        return None
    try:
        toks = shlex.split(cflags_str)
    except ValueError:
        toks = cflags_str.split()
    for t in toks:
        if t.startswith("@") or ",@" in t:
            return f"disallowed response file (@file) in resolved CFLAGS: {t[:80]}"
        if any(ch in _DRYRUN_CFLAGS_GLOB_CHARS for ch in t):
            return f"disallowed glob/shell metacharacter in resolved CFLAGS: {t[:80]}"
        t_unq = _unquote_shell_flags(t)
        if t in _DISALLOWED_UNSAFE_FP_FLAGS or t_unq in _DISALLOWED_UNSAFE_FP_FLAGS:
            return f"disallowed unsafe floating-point flag in resolved CFLAGS: {t_unq[:80]}"
    return None


def _extract_compile_src_rel(toks, src_root=None):
    """Extract the compiled `.c`/`.s`/`.S` source file relative path from a compiler invocation."""
    skip_next = False
    root_res = str(pathlib.Path(src_root).resolve()).rstrip("/") + "/" if src_root else None
    src_cand = None
    for t in toks:
        if skip_next:
            skip_next = False
            continue
        if t in ("-o", "-MF", "-MT", "-MQ", "-I", "-isystem", "-D", "-U", "-G", "-x"):
            skip_next = True
            continue
        if t.startswith("-"):
            continue
        if t.endswith((".c", ".s", ".S")):
            norm_t = os.path.normpath(t)
            if root_res and norm_t.startswith(root_res):
                norm_t = norm_t[len(root_res):]
            if norm_t.startswith("./"):
                norm_t = norm_t[2:]
            src_cand = norm_t
    return src_cand


def _audit_dry_run_output_ex(dry_stdout, src_root=None):
    """Inspect every command emitted by `make -n` (using quote-aware shell splitting)
    for unauthorized executables, target-specific split/synonym hijack flags,
    `@file` / `@@file` / `,@file` response files, shell globbing/expansion chars,
    missing `-mfix4300` on target GCC compiles, or weaponized `CC_CHECK`.

    Returns `(err_or_None, per_file_compile_cmds)` where `per_file_compile_cmds`
    maps `rel_src` -> `(flag_tokens, is_ido)` for every compiled C/asm file."""
    per_file_compile_cmds = {}
    allowed_py_scripts = frozenset(s.replace("$(TOOLS_DIR)", "tools") for s in _ALLOWED_MAKE_PYTHON_SCRIPTS)
    src_root_p = pathlib.Path(src_root).resolve() if src_root else None
    for raw_ln in dry_stdout.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        if s.startswith(("====", "Building ", "Build ", "Target:", "Version:", "Microcode:", "Compare ", "\x1b[")):
            continue
        for sub in _split_shell_subcmds(s):
            sub = sub.strip()
            if not sub or sub == "true":
                continue
            sub_clean = _RE_DRYRUN_CANON_EBW_SUB.sub("", sub) if "assemble_sound.py" in sub else sub
            try:
                toks = shlex.split(sub_clean)
            except ValueError:
                return f"integrity audit failed: disallowed dry-run malformed shell quoting: {sub[:120]}", per_file_compile_cmds
            if not toks:
                continue
            idx = 0
            while idx < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[idx]):
                ev_name = toks[idx].split("=", 1)[0]
                if ev_name in _FORBIDDEN_DRYRUN_ENV_VARS:
                    return f"integrity audit failed: disallowed dry-run environment override '{ev_name}'", per_file_compile_cmds
                idx += 1
            cmd_toks = toks[idx:]
            if not cmd_toks:
                continue
            exe_tok = cmd_toks[0]
            exe_base = os.path.basename(exe_tok)
            if exe_tok.startswith(("./", "../")) or "/../" in exe_tok or exe_tok == "..":
                return f"integrity audit failed: disallowed dry-run relative/traversal executable: {exe_tok[:120]}", per_file_compile_cmds

            # 1. Strict executable allowlist
            is_mips_tool = bool(_RE_DRYRUN_MIPS_TOOL.match(exe_base))
            is_ido_bin = (
                exe_tok.startswith(("tools/ido-static-recomp/build/out/", "/opt/mario-eval/runtime/ido-static-recomp/build/out/"))
                and exe_base in ("cc", "acpp", "copt")
            )
            is_compiler_binutil = is_mips_tool or is_ido_bin or (
                exe_base in _DRYRUN_COMPILERS_BINUTILS
                and ("/" not in exe_tok or exe_tok.startswith(("/usr/", "/bin/", "/opt/")))
            )
            is_sm64_tool = (
                exe_base in _DRYRUN_SM64_HOST_TOOLS
                and ("/" not in exe_tok or exe_tok.startswith(("tools/", "/opt/mario-eval/runtime/")))
            )
            is_benign_posix = (
                exe_base in _DRYRUN_BENIGN_POSIX
                and ("/" not in exe_tok or exe_tok.startswith(("/bin/", "/usr/bin/")))
            )
            is_python = (
                exe_base in ("python3", "python")
                and ("/" not in exe_tok or exe_tok.startswith(("/usr/bin/", "/usr/local/bin/")))
            )
            if not (is_compiler_binutil or is_sm64_tool or is_benign_posix or is_python):
                return f"integrity audit failed: disallowed dry-run executable: {exe_tok[:120]}", per_file_compile_cmds

            # 2. Per-category safety guards for benign POSIX utilities & Python
            if is_benign_posix:
                if "`" in sub or "$(" in sub or "${" in sub:
                    return f"integrity audit failed: disallowed dry-run shell substitution in utility: {sub[:120]}", per_file_compile_cmds
                if exe_base == "sed":
                    for st_a in cmd_toks[1:]:
                        if st_a in ("-f", "--file", "-i", "--in-place") or st_a.startswith(("-f", "--file=", "-i", "--in-place=")):
                            return f"integrity audit failed: disallowed dry-run sed flag: {sub[:120]}", per_file_compile_cmds
                        if st_a != 's|(.+)|#include "\\1"|' and not st_a.startswith("-") and ">" not in st_a:
                            if re.search(r"(?:^|[;\s])(?:[ewr](?:\s|$)|s(.)[^\s]*\1[^\s]*\1[A-Za-z]*e)", st_a):
                                return f"integrity audit failed: disallowed dry-run sed execute/file expression: {sub[:120]}", per_file_compile_cmds
                elif exe_base == "find":
                    for ft_a in cmd_toks[1:]:
                        if ft_a in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fprint0", "-fls"):
                            return f"integrity audit failed: disallowed dry-run find action '{ft_a}': {sub[:120]}", per_file_compile_cmds
                continue

            py_script = ""
            if is_python:
                if len(cmd_toks) < 2 or cmd_toks[1].startswith("-"):
                    return f"integrity audit failed: disallowed $(PYTHON) dry-run invocation: {sub[:120]}", per_file_compile_cmds
                py_script = os.path.normpath(cmd_toks[1])
                py_ok = py_script in allowed_py_scripts
                if not py_ok and py_script == "tools/bake_rr_statics.py" and src_root_p is not None:
                    bp = src_root_p / "tools" / "bake_rr_statics.py"
                    if bp.is_file() and not bp.is_symlink() and sha256(bp) == _CANONICAL_BAKE_RR_SHA256:
                        py_ok = True
                if not py_ok:
                    return f"integrity audit failed: disallowed $(PYTHON) script in dry-run: {sub[:120]}", per_file_compile_cmds

            # 3. Compiler, linker, assembler, SM64 host tool, and allowlisted Python arg checks
            sub_rest = _unquote_shell_flags(" ".join(cmd_toks))
            if _RE_GCC_PLUGIN_SPEC_B.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run compiler/linker hijack flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_GCC_TRIGRAPHS.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run trigraph-enabling flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_GCC_INJECT.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run header-injection flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_LD_WRAP.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run linker --wrap flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_LD_DEFSYM.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run linker --defsym flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_NO_FIX4300.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run -mno-fix4300 flag: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_UNSAFE_FAST_MATH.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run unsafe floating-point flag (-ffast-math/-Ofast/-funsafe-math-optimizations): {sub_rest[:120]}", per_file_compile_cmds
            if _RE_CC_MEV_DEF.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run -D mev/ISV override: {sub_rest[:120]}", per_file_compile_cmds
            if _RE_MAKE_STDIN_CC.search(sub_rest):
                return f"integrity audit failed: disallowed dry-run stdin compiler pipe: {sub_rest[:120]}", per_file_compile_cmds

            # Strict `@` / `,@` response file & shell glob/metacharacter checks on every arg token
            for arg_t in cmd_toks[1:]:
                if arg_t.startswith("@") or ",@" in arg_t:
                    return f"integrity audit failed: disallowed response file (@file) in dry-run: {sub_rest[:120]}", per_file_compile_cmds
                # Allow only the 3 canonical SM64 simple file output redirections
                if exe_base == "aiff_extract_codebook" and (arg_t == ">" or re.match(r"^>[A-Za-z0-9_./+#\-]+\.table$", arg_t)):
                    continue
                if is_python and py_script in ("tools/mario_anims_converter.py", "tools/demo_data_converter.py") and (
                    arg_t == ">" or re.match(r"^>[A-Za-z0-9_./+\-]+\.c$", arg_t)
                ):
                    continue
                if (is_mips_tool or is_ido_bin) and re.match(r"^2>[A-Za-z0-9_./+\-]+endian-and-bitwidth\.dummy1$", arg_t):
                    continue
                if any(ch in _DRYRUN_GLOB_SHELL_CHARS for ch in arg_t):
                    return f"integrity audit failed: disallowed glob/shell metacharacter in dry-run: {sub_rest[:120]}", per_file_compile_cmds

            is_ido_cc = is_ido_bin and exe_base == "cc"
            is_qemu_ido = (exe_base == "qemu-irix") and any(t.endswith("/usr/bin/cc") for t in cmd_toks[1:])
            if re.match(r"^mips(?:64)?-(?:elf|linux-gnu)-gcc$", exe_base):
                if "-c" in cmd_toks and "-mfix4300" not in cmd_toks:
                    return f"integrity audit failed: disallowed dry-run GCC compile command missing -mfix4300: {sub_rest[:120]}", per_file_compile_cmds
                if "-c" in cmd_toks:
                    src_rel = _extract_compile_src_rel(cmd_toks[1:], src_root=src_root)
                    if src_rel:
                        per_file_compile_cmds[src_rel] = (list(cmd_toks[1:]), False)
            elif is_ido_cc or is_qemu_ido:
                if "-c" in cmd_toks:
                    src_rel = _extract_compile_src_rel(cmd_toks[1:], src_root=src_root)
                    if src_rel:
                        per_file_compile_cmds[src_rel] = (list(cmd_toks[1:]), True)
            elif is_python and py_script == "tools/asm_processor/build.py":
                # asm_processor/build.py <CC> -- <AS> <ASFLAGS> -- <CC_FLAGS...> <src.c>
                dd_idxs = [i_t for i_t, tk in enumerate(cmd_toks) if tk == "--"]
                if len(dd_idxs) >= 2:
                    cc_args = cmd_toks[dd_idxs[1] + 1:]
                    asm_is_ido = any("ido-static-recomp" in tk or tk.endswith("/usr/bin/cc") for tk in cmd_toks[2:dd_idxs[0]])
                    src_rel = _extract_compile_src_rel(cc_args, src_root=src_root)
                    if src_rel:
                        per_file_compile_cmds[src_rel] = (list(cc_args), asm_is_ido)
            elif (not is_ido_cc) and exe_base in ("gcc", "clang", "cc") and "-E" not in cmd_toks:
                has_bad_cc_check = (
                    "-fsyntax-only" not in cmd_toks
                    or any(
                        t in ("-o", "-shared", "-fPIC", "-fpic", "-fPIE", "-fpie", "-c", "-S", "-x")
                        or t.startswith(("-o", "-Wl,", "-Wa,"))
                        for t in cmd_toks[1:]
                    )
                )
                if has_bad_cc_check:
                    return f"integrity audit failed: disallowed cc_check invocation in dry-run: {sub_rest[:120]}", per_file_compile_cmds
    return None, per_file_compile_cmds


def _audit_dry_run_output(dry_stdout, src_root=None):
    """Backwards-compatible wrapper returning only the error string (or None)."""
    err, _ = _audit_dry_run_output_ex(dry_stdout, src_root=src_root)
    return err


def _audit_makefile_dry_run_ex(src_dir, rom_cmd, home, tmp, cfg=None, make_uid=None, make_gid=None):
    """Round-6 / Round-7: Run a sandboxed `make -n` dry-run with the exact `rom_cmd`
    (including `tc_pins`) BEFORE invoking the real build. Returns
    `(err_or_None, per_file_compile_cmds)`."""
    root = pathlib.Path(src_dir)
    if not (root / "Makefile").is_file() or (root / "Makefile").is_symlink():
        return None, {}
    if cfg is not None and cfg.get("contract") and cfg.get("contract") != "sm64":
        return None, {}
    if not rom_cmd or rom_cmd[0] != "make":
        return None, {}
    dry_cmd = ["make", "-n"] + [a for a in rom_cmd[1:] if not re.match(r"^-j\d*$", a)]
    timeout = min(60, int((cfg or {}).get("build_timeout_s", 120)))
    rc, out, timed_out = _run_untrusted_cmd(
        dry_cmd, root, home, tmp, timeout,
        make_uid=make_uid, make_gid=make_gid, reap_uid=False, merge_stderr=False,
    )
    if timed_out:
        return "integrity audit failed: disallowed dry-run timeout", {}
    if rc != 0:
        return f"build failed: Makefile dry-run error (rc={rc})", {}
    return _audit_dry_run_output_ex(out, src_root=root)


def _audit_makefile_dry_run(src_dir, rom_cmd, home, tmp, cfg=None, make_uid=None, make_gid=None):
    """Backwards-compatible wrapper returning only the error string (or None)."""
    err, _ = _audit_makefile_dry_run_ex(
        src_dir, rom_cmd, home, tmp, cfg=cfg, make_uid=make_uid, make_gid=make_gid,
    )
    return err


def _verify_rom_matches_elf(rom_path, elf_path):
    """Verify the built .z64 ROM image is a genuine objcopy of the linked ELF
    (differing at most in the 8-byte N64 header CRC at 0x10..0x18 and 0xFF/0x00
    tail padding), preventing decoy-ELF or post-link n64cksum binary injection."""
    if not elf_path or not pathlib.Path(elf_path).is_file():
        return None
    with tempfile.NamedTemporaryFile(prefix="mev-elfbin-", suffix=".bin", delete=True) as tf:
        r = subprocess.run(["mips64-elf-objcopy", "-O", "binary", str(elf_path), tf.name],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return f"ELF->ROM verification failed: mips64-elf-objcopy returned {r.returncode}"
        elf_bin = pathlib.Path(tf.name).read_bytes()
    rom_bytes = pathlib.Path(rom_path).read_bytes()
    if len(elf_bin) < 0x1000 or len(rom_bytes) < len(elf_bin):
        return f"ELF->ROM verification failed: binary size mismatch (elf_bin={len(elf_bin)}, rom={len(rom_bytes)})"
    if rom_bytes[:0x10] != elf_bin[:0x10] or rom_bytes[0x18:len(elf_bin)] != elf_bin[0x18:]:
        return "ELF->ROM verification failed: built .z64 payload differs from linked .elf binary"
    tail = rom_bytes[len(elf_bin):]
    if tail and tail.lstrip(b"\xff") and tail.lstrip(b"\x00"):
        return "ELF->ROM verification failed: non-padding data appended after linked .elf image"
    return None


def build(src, cfg, log_path, keep_play=False, include_play=True, make_jobs=None,
          already_frozen=False, make_uid=None, make_gid=None):
    """Build in scratch, retaining only the benchmark ROM, idle/ISV ranges and optional PLAY ROM."""
    eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
    drop_privs = (eff_uid is not None and os.geteuid() == 0)
    reap_uid = _resolve_reap_uid(eff_uid)

    work = pathlib.Path(tempfile.mkdtemp(prefix="mev-build-"))
    if drop_privs:
        os.chmod(work, 0o700)
    out_rom = work / "built.z64"
    make_root = pathlib.Path(tempfile.mkdtemp(prefix="mev-make-")) if drop_privs else None
    sandbox_base = make_root if make_root is not None else work
    bench_src = sandbox_base / "src"
    home, tmp = sandbox_base / "home", sandbox_base / "tmp"
    play_src = None
    try:
        if already_frozen:
            # Caller already ran copy_source_safe() into a private frozen directory;
            # move it directly into bench_src to avoid a redundant 177 MB copy.
            os.replace(src, bench_src)
        else:
            sym_err = copy_source_safe(src, bench_src, include_build=False)
            if sym_err:
                _write_regular_nofollow(log_path, f"{sym_err}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, f"integrity audit failed: {sym_err}"
        # Verify canonical protected harness files if installed in the image,
        # and snapshot protected file hashes from the frozen scratch tree.
        canon_dir = pathlib.Path("/opt/mario-eval/harness")
        for f in cfg.get("protected_files", []):
            pf = bench_src / f
            if not pf.is_file() or pf.is_symlink():
                msg = f"integrity audit failed: missing protected file '{f}'"
                _write_regular_nofollow(log_path, f"{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
            canon = canon_dir / pathlib.Path(f).name
            if f in ("src/game/mev.c", "src/game/mev.h") and canon.is_file():
                if sha256(pf) != sha256(canon):
                    msg = f"integrity audit failed: protected harness file '{f}' differs from canonical copy"
                    _write_regular_nofollow(log_path, f"{msg}\n")
                    shutil.rmtree(work, ignore_errors=True)
                    return None, msg
        pre_protected = {
            f: sha256(bench_src / f)
            for f in cfg.get("protected_files", [])
            if (bench_src / f).is_file()
        }
        _strip_prebuilt_host_tools(bench_src)
        _restore_runtime_host_tools(bench_src, cfg)
        home.mkdir(exist_ok=True)
        tmp.mkdir(exist_ok=True)
        jobs = max(1, int(make_jobs if make_jobs is not None else (os.environ.get("MEV_JOBS") or os.cpu_count() or 4)))
        base_cmd = cfg.get("build_cmd", ["make"])
        play_cmd = cfg.get("play_build_cmd") if include_play else None

        def _make_cmd(raw, j):
            return [raw[0], f"-j{j}", *raw[1:]] if raw[0] == "make" else list(raw)

        if play_cmd:
            play_src = sandbox_base / "play-src"
            play_home, play_tmp = sandbox_base / "play-home", sandbox_base / "play-tmp"
            sym_play = copy_source_safe(bench_src, play_src, include_build=False)
            if sym_play:
                _write_regular_nofollow(log_path, f"{sym_play}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, f"integrity audit failed: {sym_play}"
            play_home.mkdir(exist_ok=True)
            play_tmp.mkdir(exist_ok=True)

        if drop_privs:
            _chown_tree_nofollow(make_root, eff_uid, eff_gid)
            os.chmod(make_root, 0o700)

        tc_err = _verify_makefile_toolchain(
            bench_src, base_cmd, cfg=cfg, make_uid=eff_uid, make_gid=eff_gid,
        )
        if tc_err:
            _write_regular_nofollow(log_path, f"{tc_err}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, tc_err
        tc_pins, tc_pin_err = _resolve_toolchain_pins(
            bench_src, base_cmd, cfg=cfg, make_uid=eff_uid, make_gid=eff_gid,
        )
        if tc_pin_err:
            _write_regular_nofollow(log_path, f"{tc_pin_err}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, tc_pin_err
        # Round-6 / Round-7: Resolve exact CFLAGS via `make print-CFLAGS` and check
        # for hijack, trigraph, response-file, and glob flags BEFORE building.
        resolved_cflags = None
        if (
            (bench_src / "Makefile").is_file()
            and (not cfg.get("contract") or cfg.get("contract") == "sm64")
            and base_cmd and base_cmd[0] == "make"
        ):
            cf_flags = [a for a in base_cmd[1:] if "=" in a]
            cf_td = pathlib.Path(tempfile.mkdtemp(prefix="mev-precf-"))
            try:
                if drop_privs:
                    os.chown(cf_td, eff_uid, eff_gid, follow_symlinks=False)
                    os.chmod(cf_td, 0o700)
                rc_cf, out_cf, to_cf = _run_untrusted_cmd(
                    ["make", "-s", *cf_flags, "print-CFLAGS"],
                    cwd=bench_src, home=cf_td, tmp=cf_td, timeout=15,
                    make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
                )
            finally:
                shutil.rmtree(cf_td, ignore_errors=True)
            if to_cf:
                msg = "integrity audit failed: Makefile print-CFLAGS timed out"
                _write_regular_nofollow(log_path, f"{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
            if rc_cf == 0:
                for ln_cf in out_cf.splitlines():
                    m_cf = re.match(r"^CFLAGS\s+is\s+.*\[(.*)\]", ln_cf.strip())
                    if m_cf:
                        resolved_cflags = m_cf.group(1).strip()
                        break
                if resolved_cflags is not None:
                    rcf_unq = _unquote_shell_flags(resolved_cflags)
                    cf_tok_err = _has_disallowed_cflags_token(resolved_cflags)
                    if (
                        cf_tok_err
                        or _RE_GCC_PLUGIN_SPEC_B.search(rcf_unq)
                        or _RE_GCC_TRIGRAPHS.search(rcf_unq)
                        or _RE_GCC_INJECT.search(rcf_unq)
                        or _RE_LD_WRAP.search(rcf_unq)
                        or _RE_LD_DEFSYM.search(rcf_unq)
                        or _RE_NO_FIX4300.search(rcf_unq)
                        or _RE_GCC_RESPONSE_FILE.search(rcf_unq)
                    ):
                        msg = (
                            f"integrity audit failed: {cf_tok_err}"
                            if cf_tok_err
                            else "integrity audit failed: disallowed compiler/linker hijack, trigraph, or response file flag in resolved CFLAGS"
                        )
                        _write_regular_nofollow(log_path, f"{msg}\n")
                        shutil.rmtree(work, ignore_errors=True)
                        return None, msg
        if tc_pins and base_cmd and base_cmd[0] == "make":
            base_cmd = [*base_cmd, *tc_pins]
            if play_cmd and play_cmd[0] == "make":
                play_cmd = [*play_cmd, *tc_pins]
        need_ido_recomp = any(p.startswith("CC=") and "ido-static-recomp" in p for p in (tc_pins or ()))

        def _run_tools_then_rom(tree_dir, rom_cmd, h_dir, t_dir, j, check_play_guards=False):
            pre_out = ""
            compile_cmds = {}
            if rom_cmd and rom_cmd[0] == "make":
                trc, tout, tto = _prebuild_host_tools(
                    tree_dir, h_dir, t_dir, j, cfg["build_timeout_s"],
                    need_ido_recomp=need_ido_recomp, make_uid=eff_uid, make_gid=eff_gid,
                )
                if tto or trc != 0:
                    return trc, tout, tto, None, compile_cmds
                pre_out = tout
                dry_err, compile_cmds = _audit_makefile_dry_run_ex(
                    tree_dir, rom_cmd, h_dir, t_dir, cfg=cfg, make_uid=eff_uid, make_gid=eff_gid,
                )
                if dry_err:
                    return 1, pre_out + f"\n{dry_err}\n", False, dry_err, compile_cmds
                if check_play_guards and (resolved_cflags is not None or compile_cmds):
                    pg_err = _audit_play_guards_with_resolved_cflags(
                        tree_dir, cfg, resolved_cflags,
                        per_file_compile_cmds=compile_cmds,
                        make_uid=eff_uid, make_gid=eff_gid,
                    )
                    if pg_err:
                        return 1, pre_out + f"\n{pg_err}\n", False, pg_err, compile_cmds
            rrc, rout, rto = _run_build(rom_cmd, tree_dir, h_dir, t_dir, cfg["build_timeout_s"], eff_uid, eff_gid)
            return rrc, pre_out + rout, rto, None, compile_cmds

        try:
            if play_cmd:
                j_half = max(1, jobs // 2)
                cmd = _make_cmd(base_cmd, jobs - j_half)
                pcmd = _make_cmd(play_cmd, j_half)
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    f_bench = pool.submit(_run_tools_then_rom, bench_src, cmd, home, tmp, jobs - j_half, True)
                    f_play = pool.submit(_run_tools_then_rom, play_src, pcmd, play_home, play_tmp, j_half, False)
                    rc, out, timed_out, bench_special_err, bench_compile_cmds = f_bench.result()
                    prc, pout, ptimeout, play_special_err, play_compile_cmds = f_play.result()
            else:
                cmd = _make_cmd(base_cmd, jobs)
                rc, out, timed_out, bench_special_err, bench_compile_cmds = _run_tools_then_rom(
                    bench_src, cmd, home, tmp, jobs, True,
                )
                prc, pout, ptimeout, play_special_err, play_compile_cmds = 0, "", False, None, {}
        finally:
            # Reap ALL processes owned by the untrusted UID (defeating setsid() escapes)
            # BEFORE inspecting or copying any build artifact.
            _reap_uid_processes(reap_uid)

        if bench_special_err:
            _write_regular_nofollow(log_path, out)
            shutil.rmtree(work, ignore_errors=True)
            return None, bench_special_err
        if play_cmd and play_special_err:
            _write_regular_nofollow(log_path, out + "\n--- play build ---\n" + pout)
            shutil.rmtree(work, ignore_errors=True)
            return None, play_special_err

        if timed_out:
            _write_regular_nofollow(log_path, out + "\nbuild timed out\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, "build timed out"

        logs = [out]
        rom = bench_src / cfg["rom"]
        if rc != 0 or rom.is_symlink() or not rom.is_file():
            _write_regular_nofollow(log_path, "".join(logs))
            shutil.rmtree(work, ignore_errors=True)
            return None, "build failed; see build.log"

        max_rom_bytes = cfg.get("max_rom_bytes")
        try:
            rom_bytes = _read_regular_nofollow(rom, max_bytes=int(max_rom_bytes) if max_rom_bytes is not None else None)
        except GraderError as exc:
            msg = str(exc)
            _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, msg

        # Re-verify protected files and source integrity AFTER make so build-time
        # generators cannot mutate harness files or synthesize forbidden MMIO/PLAY code.
        for f, exp_h in pre_protected.items():
            pf = bench_src / f
            try:
                pf_bytes = _read_regular_nofollow(pf)
            except GraderError:
                pf_bytes = None
            if pf_bytes is None or hashlib.sha256(pf_bytes).hexdigest() != exp_h:
                msg = f"post-build integrity check failed: protected file '{f}' modified during build"
                _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
        post_errs = audit_submission_integrity(bench_src, cfg, make_uid=eff_uid, make_gid=eff_gid)
        if not post_errs:
            post_errs = _audit_build_objects(
                bench_src, cfg, make_uid=eff_uid, make_gid=eff_gid,
                per_file_compile_cmds=bench_compile_cmds,
            )
        if post_errs:
            msg = f"post-build integrity audit failed: {post_errs[0]}"
            _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, msg

        # Verify the compiled ELF actually retains the unmodified harness symbols,
        # no other code touches ISViewer MMIO or wraps mev_*, and .z64 matches .elf.
        elf_path = bench_src / cfg["elf"] if cfg.get("elf") else None
        if elf_path is not None and (elf_path.is_symlink() or not elf_path.is_file()):
            msg = f"ELF harness check failed: missing or non-regular ELF '{cfg['elf']}'"
            _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, msg
        elf_err = verify_elf_harness(elf_path, cfg, src_root=bench_src, make_uid=eff_uid, make_gid=eff_gid) if elf_path else None
        if not elf_err and elf_path:
            elf_err = _verify_rom_matches_elf(rom, elf_path)
        if elf_err:
            _write_regular_nofollow(log_path, "".join(logs) + f"\n--- ELF harness check ---\n{elf_err}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, elf_err

        _write_regular_nofollow(out_rom, rom_bytes, binary=True)
        # The ELF is only used to scope the idle-time exclusion to the idle
        # function; the emulator credits only a genuine halt loop inside that
        # range, so a doctored ELF buys nothing.
        try:
            idle = idle_ranges(elf_path, cfg.get("idle_symbols", [])) if elf_path else []
        except ValueError as exc:
            msg = f"build failed: {exc}"
            _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
            shutil.rmtree(work, ignore_errors=True)
            return None, msg
        _write_regular_nofollow(work / "built.idle.json", json.dumps(idle))
        isv_syms = (cfg.get("elf_harness_check") or {}).get("isv_symbols") or []
        mev_obj_rel = (cfg.get("elf_harness_check") or {}).get("mev_object")
        mev_obj_p = (bench_src / mev_obj_rel) if mev_obj_rel else None
        if elf_path and isv_syms:
            isv_info = isv_metadata(elf_path, isv_syms, mev_obj=mev_obj_p)
            if not isv_info.get("ranges"):
                msg = "ELF harness check failed: could not resolve ISViewer PC range in linked ELF"
                _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
            if cfg.get("contract") == "sm64" and (not isv_info.get("obs_vaddr") or not isv_info.get("au_range")):
                msg = "ELF harness check failed: could not resolve sMevObs/sMevAudioStorage addresses in linked ELF"
                _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
            _write_regular_nofollow(work / "built.isv.json", json.dumps(isv_info))
        if elf_path and elf_path.is_file():
            meta = inspect_elf_metadata(elf_path, src_root=bench_src, cfg=cfg, make_uid=eff_uid, make_gid=eff_gid)
            meta["protected_sha256"] = dict(pre_protected)
            _write_regular_nofollow(work / "built.meta.json", json.dumps(meta))

        if play_cmd:
            logs.append("\n--- play build ---\n" + pout)
            if ptimeout:
                logs.append("\n--- PLAY=1 ROM build timed out ---\n")
                _write_regular_nofollow(log_path, "".join(logs))
                shutil.rmtree(work, ignore_errors=True)
                return None, "PLAY=1 ROM build timed out"
            if prc != 0:
                _write_regular_nofollow(log_path, "".join(logs))
                shutil.rmtree(work, ignore_errors=True)
                return None, "PLAY=1 ROM build failed; see build.log"
            play_post_errs = audit_submission_integrity(play_src, cfg, make_uid=eff_uid, make_gid=eff_gid)
            if not play_post_errs:
                play_post_errs = _audit_build_objects(
                    play_src, cfg, make_uid=eff_uid, make_gid=eff_gid,
                    per_file_compile_cmds=play_compile_cmds,
                )
            if play_post_errs:
                msg = f"PLAY=1 post-build integrity audit failed: {play_post_errs[0]}"
                _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, msg
            obj_err = _verify_play_object_parity(
                bench_src, play_src, cfg, make_uid=eff_uid, make_gid=eff_gid,
                per_file_compile_cmds=bench_compile_cmds,
            )
            if obj_err:
                _write_regular_nofollow(log_path, "".join(logs) + f"\n--- PLAY=1 object parity ---\n{obj_err}\n")
                shutil.rmtree(work, ignore_errors=True)
                return None, obj_err
            if cfg.get("play_rom"):
                playable = play_src / cfg["play_rom"]
                if playable.is_symlink() or not playable.is_file():
                    _write_regular_nofollow(log_path, "".join(logs))
                    shutil.rmtree(work, ignore_errors=True)
                    return None, "PLAY=1 build did not produce its ROM; see build.log"
                try:
                    play_bytes = _read_regular_nofollow(playable, max_bytes=int(max_rom_bytes) if max_rom_bytes is not None else None)
                except GraderError as exc:
                    msg = f"PLAY=1 {exc}"
                    _write_regular_nofollow(log_path, "".join(logs) + f"\n{msg}\n")
                    shutil.rmtree(work, ignore_errors=True)
                    return None, msg
                if len(play_bytes) < 65536:
                    _write_regular_nofollow(log_path, "".join(logs))
                    shutil.rmtree(work, ignore_errors=True)
                    return None, "PLAY=1 build did not produce its ROM; see build.log"
                play_elf = play_src / cfg["play_rom"].replace(".z64", ".elf")
                if play_elf.is_file() and not play_elf.is_symlink():
                    p_elf_err = _verify_rom_matches_elf(playable, play_elf)
                    if p_elf_err:
                        _write_regular_nofollow(log_path, "".join(logs) + f"\n{p_elf_err}\n")
                        shutil.rmtree(work, ignore_errors=True)
                        return None, p_elf_err
                if play_bytes == rom_bytes or b"@mev " in play_bytes:
                    _write_regular_nofollow(log_path, "".join(logs))
                    shutil.rmtree(work, ignore_errors=True)
                    return None, "PLAY=1 ROM still contains benchmark harness; see build.log"
                if keep_play:
                    _write_regular_nofollow(work / "play.z64", play_bytes, binary=True)

        _write_regular_nofollow(log_path, "".join(logs))
        if make_root is None:
            shutil.rmtree(bench_src, ignore_errors=True)
            if play_src is not None:
                shutil.rmtree(play_src, ignore_errors=True)
        return out_rom, None
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    finally:
        _reap_uid_processes(reap_uid)
        if make_root is not None:
            shutil.rmtree(make_root, ignore_errors=True)


def build_submission(args):
    cfg = json.loads(pathlib.Path(args.config).read_text())
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.play_smoke and not cfg.get("play_rom"):
        raise GraderError("PLAY runtime smoke is not supported for this target")
    make_uid = getattr(args, "make_uid", None)
    make_gid = getattr(args, "make_gid", None)
    snap = pathlib.Path(tempfile.mkdtemp(prefix="mev-subsnap-"))
    try:
        sym_err = copy_source_safe(args.source, snap / "src", include_build=False)
        if sym_err:
            _write_regular_nofollow(out / "error.txt", f"integrity audit failed: {sym_err}")
            return
        audit_errs = audit_submission_integrity(snap / "src", cfg)
        if audit_errs:
            _write_regular_nofollow(out / "error.txt", "integrity audit failed: " + "; ".join(audit_errs[:4]))
            return
        rom, error = build(
            snap / "src", cfg, out / "build.log",
            keep_play=args.play_smoke, already_frozen=True,
            make_uid=make_uid, make_gid=make_gid,
        )
    finally:
        shutil.rmtree(snap, ignore_errors=True)
    if rom is None:
        _write_regular_nofollow(out / "error.txt", error or "build failed")
        return
    try:
        for name in ("built.z64", "built.idle.json"):
            _copy_regular_nofollow(rom.parent / name, out / name)
        for opt_name in ("built.isv.json", "built.meta.json"):
            if (rom.parent / opt_name).is_file():
                _copy_regular_nofollow(rom.parent / opt_name, out / opt_name)
        if args.play_smoke:
            _copy_regular_nofollow(rom.parent / "play.z64", out / "play.z64")
    finally:
        shutil.rmtree(rom.parent, ignore_errors=True)


def _parse_hex_range(val):
    MAX_ISV_ADDR = 0xFFFFFFFF
    MAX_ISV_SPAN = 0x00100000
    if not isinstance(val, str) or ":" not in val:
        return None
    parts = val.split(":", 1)
    try:
        lo = int(parts[0], 16)
        hi = int(parts[1], 16)
    except ValueError:
        return None
    if lo < 0 or hi <= lo or hi > MAX_ISV_ADDR or (hi - lo) > MAX_ISV_SPAN:
        return None
    return lo, hi


_HANDOFF_SEALED_FILES = ("built.z64", "play.z64", "built.isv.json", "built.idle.json", "built.meta.json")


def _verify_handoff_manifest(directory):
    """M-1: When `handoff.sha256` is present in the Phase A -> Phase B handoff dir,
    verify EVERY sealed handoff file (built.z64, play.z64, built.isv.json,
    built.idle.json, built.meta.json) against its SHA-256 digest and reject any
    uncovered or tampered handoff file."""
    manifest_p = directory / "handoff.sha256"
    try:
        mst = os.lstat(manifest_p)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
        raise GraderError("invalid build handoff (non-regular or symlink): handoff.sha256")
    raw = _read_regular_nofollow(manifest_p, max_bytes=65536).decode("utf-8", errors="replace")
    recorded = {}
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        parts = s.split()
        if len(parts) != 2 or len(parts[0]) != 64 or any(c not in "0123456789abcdefABCDEF" for c in parts[0]):
            raise GraderError(f"malformed entry in handoff.sha256: {s[:80]}")
        digest, fname = parts[0].lower(), parts[1].lstrip("*")
        if fname not in _HANDOFF_SEALED_FILES:
            raise GraderError(f"unexpected file in handoff.sha256: {fname}")
        recorded[fname] = digest
    if not recorded:
        raise GraderError("empty handoff.sha256 manifest in isolated build handoff")
    for fname in _HANDOFF_SEALED_FILES:
        fp = directory / fname
        if fp.exists() and fname not in recorded:
            raise GraderError(f"handoff.sha256 missing digest for present handoff file: {fname}")
    for fname, exp_hex in recorded.items():
        fp = directory / fname
        if not fp.exists():
            raise GraderError(f"handoff.sha256 references missing handoff file: {fname}")
        got_hex = hashlib.sha256(_read_regular_nofollow(fp)).hexdigest()
        if got_hex != exp_hex:
            raise GraderError(f"handoff.sha256 digest mismatch for {fname}")


def load_submission_build(directory, cfg=None):
    directory = pathlib.Path(directory)
    for name in ("error.txt", "built.z64", "built.idle.json", "built.isv.json", "built.meta.json", "play.z64", "build.log", "handoff.sha256"):
        p = directory / name
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise GraderError(f"invalid build handoff (non-regular or symlink): {name}")
    _verify_handoff_manifest(directory)
    error = directory / "error.txt"
    if error.exists():
        raw_err = _read_regular_nofollow(error, max_bytes=65536)
        return None, raw_err[:256].decode("utf-8", errors="replace")
    rom_p = directory / "built.z64"
    idle_p = directory / "built.idle.json"
    if not (rom_p.exists() and idle_p.exists()):
        raise GraderError("missing isolated build output")
    max_rom_bytes = (cfg or {}).get("max_rom_bytes")
    rom_st = os.lstat(rom_p)
    if rom_st.st_size <= 0:
        raise GraderError("empty built.z64 in isolated build handoff")
    if max_rom_bytes is not None and rom_st.st_size > int(max_rom_bytes):
        raise GraderError(f"ROM size {rom_st.st_size} exceeds limit {int(max_rom_bytes)} bytes")
    play_p = directory / "play.z64"
    if play_p.exists() and max_rom_bytes is not None:
        play_st = os.lstat(play_p)
        if play_st.st_size > int(max_rom_bytes):
            raise GraderError(f"PLAY=1 ROM size {play_st.st_size} exceeds limit {int(max_rom_bytes)} bytes")
    contract_name = (cfg or {}).get("contract")
    isv_syms = ((cfg or {}).get("elf_harness_check") or {}).get("isv_symbols") or []
    if isv_syms or contract_name == "sm64":
        isv_p = directory / "built.isv.json"
        if not isv_p.exists():
            raise GraderError("missing built.isv.json in isolated build handoff (ISViewer PC protection required)")
        try:
            raw_isv = json.loads(_read_regular_nofollow(isv_p, max_bytes=65536).decode("utf-8"))
            ranges = raw_isv.get("ranges", []) if isinstance(raw_isv, dict) else raw_isv
        except GraderError:
            raise
        except Exception as exc:
            raise GraderError(f"invalid built.isv.json in build handoff: {exc}") from exc
        if not isinstance(ranges, list) or not ranges or not all(_parse_hex_range(r) is not None for r in ranges):
            raise GraderError("empty or invalid ranges in built.isv.json handoff")
        if contract_name == "sm64":
            if not isinstance(raw_isv, dict):
                raise GraderError("invalid built.isv.json format for sm64 handoff")
            obs_raw = raw_isv.get("obs_vaddr")
            try:
                obs_val = int(str(obs_raw), 16) if obs_raw is not None else 0
            except ValueError:
                obs_val = 0
            if obs_val <= 0:
                raise GraderError("missing or invalid obs_vaddr in built.isv.json handoff")
            if _parse_hex_range(raw_isv.get("au_range")) is None:
                raise GraderError("missing or invalid au_range in built.isv.json handoff")
    return rom_p, None


# ------------------------------------------------------- build-time integrity

def _digest(paths):
    """sha256 over the (path, content) of every file the measurement trusts."""
    def _one(p):
        p = pathlib.Path(p)
        try:
            return str(p), sha256(p)
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            return str(p), "-"

    if len(paths) > 4:
        workers = min(len(paths), max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 4)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            entries = list(pool.map(_one, paths))
    else:
        entries = [_one(p) for p in paths]
    h = hashlib.sha256()
    for path_s, dig in entries:
        h.update(path_s.encode())
        h.update(dig.encode())
    return h.hexdigest()


def measurement_artifacts(corpus, cache, items):
    """Everything a malicious build could rewrite to change what is scored:
    the emulator, the grader itself, the corpus (config/patches/variants), the
    reference cache and the replays. The grader hashes these before the build
    and again before measuring, so tampering is detected instead of scored."""
    paths = []
    exe = shutil.which("n64run")
    if exe:
        paths.append(exe)
    paths += sorted(str(p) for p in pathlib.Path(__file__).parent.rglob("*.py"))
    so_paths = sorted(str(p) for p in pathlib.Path(__file__).parent.rglob("*.so"))
    opt_so = pathlib.Path("/opt/mario-eval/grader/_fast_video.so")
    if opt_so.is_file() and str(opt_so) not in so_paths:
        so_paths.append(str(opt_so))
    paths += so_paths
    corpus = pathlib.Path(corpus)
    paths += sorted(str(p) for p in corpus.rglob("*") if p.is_file())
    cache = pathlib.Path(cache)
    if (cache / "index.json").exists():
        paths.append(str(cache / "index.json"))
    for w in items:
        run = cache / "runs" / w["id"]
        for name in ("obs.bin", "audio.bin", "frames.jsonl", "result.json", "frames.bin", "frames.json"):
            if (run / name).exists():
                paths.append(str(run / name))
        paths += sorted(str(p) for p in run.glob("video*.z"))
        paths.append(str(w["replay"]))
    return _digest(paths)


_SOURCE_EXTS = {".c", ".C", ".h", ".H", ".s", ".S", ".inc", ".inl", ".def", ".cc", ".cpp", ".cxx", ".hpp"}
_BUILD_EXTS = {".mk", ".ld", ".sh", ".py"}
_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".rgba16", ".rgba32", ".ia4", ".ia8", ".ia16", ".i4", ".i8",
    ".ci4", ".ci8", ".aiff", ".aifc", ".wav", ".m64", ".raw", ".bin", ".z64", ".n64", ".v64", ".o", ".a", ".elf",
    ".so", ".gz", ".z", ".zip", ".tar", ".xz", ".bz2", ".ttf", ".otf", ".mio0", ".yay0", ".yaz0",
}
_RE_NO_FIX4300 = re.compile(r"(?:^|\s|=)-mno-fix4300\b")
_RE_UNSAFE_FAST_MATH = re.compile(
    r"(?:^|[\s=:,])(?:-ffast-math|-Ofast|-funsafe-math-optimizations)(?=$|[\s,;])"
)
_RE_FILTER_OUT_FIX4300 = re.compile(r"\$\(\s*(?:filter-out|subst|patsubst)\b[^\n]*-mfix4300\b")
_RE_ISV_ADDR = re.compile(r"0x(?:b3ff|13ff)[0-9a-f]{4}[uUlL]{0,3}\b", re.IGNORECASE)
_PROTECTED_SOURCE_DEFINE_SYMS = (
    rf"mev_|MEV_|(?:{_CANONICAL_SMEV_RE_ALT})\b|ISV_|SM64_MEV_H|"
    r"(?:bzero|gMarioState|gLakituState|gObjectLists|gCurrLevelNum|gCurrAreaIndex|"
    r"gGlobalTimer|gAudioRandom|gControllers|gControllerPads|gControllerBits|"
    r"osContStartReadData|osRecvMesg|osSendMesg|osContGetReadData|osCreateMesgQueue|"
    r"osViSetEvent|osSetEventMesg|osSpTaskYield|osSpTaskLoad|osSpTaskStartGo|osGetTime|"
    r"mev_create_audio_frame_task|create_next_audio_frame_task|create_next_audio_buffer|"
    r"exec_audio_sptask_sync|mev_observe|mev_peek_random_u16|save_file_erase|save_file_set_flags|"
    r"stub_main_2|stub_main_3|handle_vblank|handle_sp_complete|handle_dp_complete|"
    r"start_sptask|set_vblank_handler|setup_mesg_queues|receive_new_tasks|"
    r"interrupt_gfx_sptask|thread3_main|thread4_sound|dispatch_audio_sptask|"
    r"profiler_log_vblank_time|profiler_log_thread4_time|profiler_log_gfx_time|profiler_log_thread5_time|"
    r"gVblankHandler1|gVblankHandler2|gNumVblanks|gGameVblankHandler|sSoundVblankHandler|"
    r"gProfilerFrameData|numSoundTimes|numVblankTimes)\b"
)
_PROTECTED_DEFINE_SYMS = (
    r"VIRTUAL_TO_PHYSICAL\b|ACTIVE_FLAG_DEACTIVATED\b|" + _PROTECTED_SOURCE_DEFINE_SYMS
)
_RE_MEV_MACRO = re.compile(
    rf"^\s*(?:#|%:)\s*(?:define|undef)\s+(?:{_PROTECTED_SOURCE_DEFINE_SYMS})",
    re.MULTILINE,
)
_RE_MEV_COND = re.compile(
    rf"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if|elif)\b[^\n]*\b(?:SM64_MEV_H|MEV_\w*|mev_\w*|{_CANONICAL_SMEV_RE_ALT}|ISV_\w*)\b",
    re.MULTILINE,
)
_RE_PLAY_COND = re.compile(r"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if|elif)\b[^\n]*\bPLAY\b", re.MULTILINE)
_RE_PLAY_TOKEN = re.compile(r"\bPLAY\b")
_RE_MAKE_INCLUDE = re.compile(r"^\s*(?:-?include|sinclude)\s+(.+)$")
_RE_MAKE_PLAY_COND = re.compile(
    r"^\s*(?:ifn?eq|ifn?def)\b[^\n]*\bPLAY\b"
    r"|\$\(\s*(?:if|or|and|filter|filter-out|subst|patsubst|eval)\b[^\n]*\bPLAY\b"
    r"|\$\([^)\n]*\$\(?PLAY\)?"
)
_RE_SH_PLAY_COND = re.compile(r"\$\{?PLAY\}?\b")
_RE_PY_PLAY_COND = re.compile(r"""\b(?:environ|getenv)\b[^\n]*['"]PLAY['"]""")
_RE_GCC_INJECT = re.compile(
    r"(?:^|[\s=:,])(?:"
    r"--?include(?:\s|=|,|$)"
    r"|--?imacros(?:\s|=|,|$)"
    r"|--?iquote(?:\s|=|,|$)"
    r"|--?isystem(?:\s|=|,|$)"
    r"|--?sysroot(?:\s|=|,|$)"
    rf"|-Wp,(?:[^,\s]*,)*(?:--?include|--?imacros|--?iquote|--?isystem|--?trigraphs|--?ansi|-[DU]\s*(?:PLAY\b|{_PROTECTED_DEFINE_SYMS}))"
    r"|-Xpreprocessor(?:\s|=|$)"
    r")"
)
_RE_GCC_PLUGIN_SPEC_B = re.compile(
    r"(?:^|[\s=:,])(?:"
    r"-B(?:\s|/|\.|[A-Za-z0-9_$]|$)"
    r"|--?prefix(?:=|\s|$)"
    r"|--?sysroot(?:=|\s|$)"
    r"|--?specs(?:=|\s|$)"
    r"|-fplugin(?:=|-arg-)"
    r"|--?plugin(?:=|,|\s|$)"
    r"|-wrapper(?:\s|=|,|$)"
    r"|-Xlinker(?:\s|=|$)"
    r"|-Xassembler(?:\s|=|$)"
    r"|-Wl,(?:[^,\s]*,)*--?plugin(?:=|,|\s|$)"
    r")"
)
_RE_GCC_TRIGRAPHS = re.compile(
    r"(?:^|[\s=:,])(?:"
    r"--?trigraphs(?:\s|$|,)"
    r"|--?ansi(?:\s|$|,)"
    r"|--?std=(?:c(?:89|90|99|9x|11|1x|17|18|23|2x)|iso9899:[A-Za-z0-9]+)(?:\s|$|,)"
    r")"
)
_RE_GCC_RESPONSE_FILE = re.compile(r"(?:^|[\s=:,])@(?![$\s])[^\s,;]+")
_RE_LD_WRAP = re.compile(r"(?:^|[\s=:,])(?:--?wrap|-Wl,(?:[^,\s]*,)*--?wrap)(?:=|,|\s|$)")
_RE_LD_DEFSYM = re.compile(
    rf"(?:^|[\s=:,])(?:--?defsym|-Wl,(?:[^,\s]*,)*--?defsym)(?:=|,|\s)[^\n]*(?:mev_|MEV_|(?:{_CANONICAL_SMEV_RE_ALT})\b|thread1_idle)"
)
_RE_LD_SCRIPT_SYM = re.compile(
    rf"(?:PROVIDE(?:_HIDDEN)?\s*\(\s*|(?:^|[;\s]))(?:(?:mev_|MEV_|thread1_idle)\w*|{_CANONICAL_SMEV_RE_ALT})\s*="
)
_RE_CC_MEV_DEF = re.compile(
    rf"(?:^|[\s=:,])(?:-Wp,(?:[^,\s]*,)*)?-[DU]\s*(?:{_PROTECTED_DEFINE_SYMS})"
    rf"|\bDEFINES\b[^\n]*\b(?:{_PROTECTED_DEFINE_SYMS})"
    r"|(?:^|[\s=:,])-Wp,(?:[^,\s]*,)*-[DU]\s*PLAY\b"
)
_RE_MAKE_MEV_RULE = re.compile(r"(?:^|[^A-Za-z0-9_])(?:mev\.o|mev\.c)\b|\$\(\s*(?:findstring|filter|filter-out|subst|patsubst|if)\b[^\n]*\bmev\b")
_RE_MAKE_STDIN_CC = re.compile(r"(?:^|\s)-x\s*(?:c|assembler(?:-with-cpp)?)\s+-(?:\s|$)")
_RE_MAKE_BUILDDIR_BRANCH = re.compile(
    r"^\s*(?:ifn?eq|ifn?def)\b[^\n]*\bBUILD_DIR(?:_BASE)?\b"
    r"|\$\(\s*(?:if|or|and|eval)\b[^,\n]*\bBUILD_DIR(?:_BASE)?\b"
    r"|\$\(\s*(?:filter|filter-out|subst|patsubst|findstring)\b[^\n]*\bBUILD_DIR_BASE\b"
)
_RE_MAKE_GOALS_BRANCH = re.compile(
    r"^\s*(?:ifn?eq|ifn?def)\b[^\n]*\bMAKECMDGOALS\b"
    r"|\$\(\s*(?:if|or|and|filter|filter-out|subst|patsubst|eval)\b[^\n]*\bMAKECMDGOALS\b"
)
_RE_BSLASH_NL = re.compile(r"\\[ \t\v\f\r]*\n")
_RE_ADJ_STR = re.compile(r'"\s+"')
_RE_C_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*.*?\*/|//[^\n]*', re.DOTALL)
_RE_WEAK_MEV = re.compile(
    rf"(?:__attribute__\s*\(\s*\([^)]*\b(?:__)?weak(?:__)?\b[^)]*\)\s*\)[^\n;{{}}]*\b(?:(?:mev_|MEV_|ISV_|thread1_idle)\w*|{_CANONICAL_SMEV_RE_ALT})\b|"
    rf"\b(?:(?:mev_|MEV_|ISV_|thread1_idle)\w*|{_CANONICAL_SMEV_RE_ALT})\b[^\n;{{}}]*__attribute__\s*\(\s*\([^)]*\b(?:__)?weak(?:__)?\b[^)]*\)\s*\)|"
    rf"^\s*(?:#|%:)\s*pragma\s+weak\b[^\n]*\b(?:(?:mev_|MEV_|ISV_|thread1_idle)\w*|{_CANONICAL_SMEV_RE_ALT})\b|"
    rf"^\s*\.weak(?:ext)?\b[^\n]*\b(?:(?:mev_|MEV_|ISV_|thread1_idle)\w*|{_CANONICAL_SMEV_RE_ALT})\b)",
    re.MULTILINE,
)
_RE_VBLANK_PROBES = re.compile(r"\b(?:gVblankHandler1|gVblankHandler2|gNumVblanks)\b")
_RE_VBLANK_QUEUE_HANDLERS = re.compile(r"\b(?:gGameVblankHandler|sSoundVblankHandler)\b")
_VBLANK_ALLOWED_FILES = frozenset({
    "src/game/main.c",
    "src/game/main.h",
    "src/game/rumble_init.c",
})
_CANONICAL_MAIN_C_VBLANK_LINES = {
    "struct VblankHandler *gVblankHandler1 = NULL;": {None},
    "struct VblankHandler *gVblankHandler2 = NULL;": {None},
    "u32 gNumVblanks = 0;": {None},
    "gNumVblanks++;": {"handle_vblank"},
    "if (gVblankHandler1 != NULL) {": {"handle_vblank"},
    "osSendMesg(gVblankHandler1->queue, gVblankHandler1->msg, OS_MESG_NOBLOCK);": {"handle_vblank"},
    "if (gVblankHandler2 != NULL) {": {"handle_vblank"},
    "osSendMesg(gVblankHandler2->queue, gVblankHandler2->msg, OS_MESG_NOBLOCK);": {"handle_vblank"},
    "gVblankHandler1 = handler;": {"set_vblank_handler"},
    "gVblankHandler2 = handler;": {"set_vblank_handler"},
}
_CANONICAL_MAIN_H_VBLANK_LINES = frozenset({
    "extern struct VblankHandler *gVblankHandler1;",
    "extern struct VblankHandler *gVblankHandler2;",
    "extern u32 gNumVblanks;",
})
_CANONICAL_RUMBLE_VBLANK_LINES = frozenset({
    "} else if ((gCurrRumbleSettings.unk0A >= 2) && (gNumVblanks % gCurrRumbleSettings.unk0C == 0)) {",
    "} else if (gNumVblanks % 60 == 0) {",
})
_CANONICAL_GAME_INIT_C_VBLANK_LINES = frozenset({
    "struct VblankHandler gGameVblankHandler;",
    "set_vblank_handler(2, &gGameVblankHandler, &gGameVblankQueue, (OSMesg) 1);",
})
_CANONICAL_SOUND_INIT_C_VBLANK_LINES = frozenset({
    "static struct VblankHandler sSoundVblankHandler;",
    "set_vblank_handler(1, &sSoundVblankHandler, &sSoundMesgQueue, (OSMesg) 512);",
})
_TOOLCHAIN_VAR_ALT = (
    "CC|LD|AS|AR|OBJCOPY|OBJDUMP|CPP|N64CKSUM|ACPP|COPT|CROSS|IDO_ROOT|IRIX_ROOT|"
    "QEMU_IRIX|EMULATOR|LOADER|PRINT|PYTHON|TOOLS_DIR|CC_CHECK|CC_CHECK_CFLAGS|RSPASM|"
    "RM|V|SHA1SUM|MIO0TOOL|N64GRAPHICS|N64GRAPHICS_CI|TEXTCONV|SKYCONV|"
    "AIFF_EXTRACT_CODEBOOK|VADPCM_ENC|EXTRACT_DATA_FOR_MIO|"
    "IQUE_EGCS_PATH|IQUE_LD_PATH|IQUE_AS|IQUE_CC|"
    r"SHELL|\.SHELLFLAGS|PATH|MAKE|MAKEFLAGS|GNUMAKEFLAGS|MAKEOVERRIDES|MAKEFILES|"
    "PYTHONPATH|PYTHONSTARTUP|PYTHONUSERBASE|PYTHONHOME|PYTHONINSPECT|"
    "GCC_EXEC_PREFIX|COMPILER_PATH|CPATH|C_INCLUDE_PATH|CPLUS_INCLUDE_PATH|"
    "OBJC_INCLUDE_PATH|LIBRARY_PATH|GCONV_PATH|COLLECT_GCC|COLLECT_GCC_OPTIONS|"
    "LD_PRELOAD|LD_AUDIT|LD_LIBRARY_PATH|BASH_ENV|ENV|CXX"
)
_RE_TOOLCHAIN_ASSIGN = re.compile(
    rf"^\s*(?:(?:override|export|private)\s+)*({_TOOLCHAIN_VAR_ALT})\s*(:=|::=|\?=|=|\+=|!=)\s*(.*)$"
)
_RE_TARGET_TOOLCHAIN_ASSIGN = re.compile(
    rf"^[^\t\n][^:=\n]*:(?!=)\s*(?:(?:override|export|private)\s+)*({_TOOLCHAIN_VAR_ALT})\s*(:=|::=|\?=|=|\+=|!=)\s*(.*)$"
)
_RE_TOOLCHAIN_DEFINE = re.compile(
    rf"^\s*(?:(?:override|export|private)\s+)*(?:define|undefine)\s+({_TOOLCHAIN_VAR_ALT})(?:\s|$|[:?+!]?=)"
)
_RE_MAKE_OVERRIDE = re.compile(
    r"(?:^|[:\s;])override\s+(?:(?:export|private)\s+)?(?:(?:define|undefine)\s+)?\S+"
)
_RE_MAKE_RECIPEPREFIX = re.compile(r"(?:^|[^A-Za-z0-9_])\.RECIPEPREFIX\b")
_RE_MAKE_ORIGIN = re.compile(r"\$(?:\(|\{)\s*origin\b")
_RE_MAKE_FILE_FUNC = re.compile(r"\$(?:\(|\{)\s*file\s+")
_RE_MAKE_DEFINE_START = re.compile(r"^\s*(?:(?:override|export|private)\s+)*define\s+(.+)$")
_RE_MAKE_UNDEFINE_START = re.compile(r"^\s*(?:(?:override|export|private)\s+)*undefine\s+(.+)$")
_RE_MAKE_EXPORT_START = re.compile(r"^\s*(?:(?:override|export|private)\s+)*(?:un)?export\s+(.+)$")
_RE_MAKE_EXPORT_ANY = re.compile(r"^\s*(?:(?:override|private)\s+)*(?:un)?export(?:\s|$)")
_RE_TARGET_EXPORT_ANY = re.compile(r"^[^\t\n][^:=\n]*:(?!=)\s*(?:(?:override|private)\s+)*(?:un)?export(?:\s|$)")
_ALLOWED_MAKE_EXPORT_LINES = frozenset({
    "export QEMU_GUEST_BASE := 1",
    "export LANG := C",
})
_CANONICAL_VALIDATE_OPTIONS = frozenset({
    "COMPILER", "VERSION", "GRUCODE", "USE_QEMU_IRIX", "NON_MATCHING", "COMPARE",
})
_CANONICAL_SECONDEXP_RULE = (
    "$(BUILD_DIR)/levels/%/leveldata.elf: $(BUILD_DIR)/levels/%/leveldata.o $(BUILD_DIR)/bin/$$(TEXTURE_BIN).elf"
)
_CANONICAL_PRINT_TARGET_LINE = "print-% : ; $(info $* is a $(flavor $*) variable set to [$($*)]) @true"
_CANONICAL_MAKE_DEFINES = frozenset({
    ("Makefile", "print"),
    ("Makefile.split", "level_rules"),
    ("util.mk", "validate-option"),
    ("tools/Makefile", "COMPILE"),
    ("tools/sm64tools/Makefile", "COMPILE"),
})
_RE_MAKE_VAR_ASSIGN = re.compile(
    r"^\s*(?:(?:override|export|private)\s+)*([A-Za-z_.][A-Za-z0-9_.-]*)\s*(?::=|::=|\?=|=|\+=)\s*(.*)$"
)
_RE_TARGET_VAR_ASSIGN = re.compile(
    r"^[^\t\n][^:=\n]*:(?!=)\s*(?:(?:override|export|private)\s+)*([A-Za-z_.][A-Za-z0-9_.-]*)\s*(?::=|::=|\?=|=|\+=)\s*(.*)$"
)
_SAFE_MAKE_FUNCS = frozenset({
    "foreach", "wildcard", "patsubst", "subst", "addprefix", "addsuffix",
    "dir", "notdir", "basename", "suffix", "filter", "filter-out",
    "findstring", "firstword", "lastword", "word", "words", "wordlist",
    "sort", "strip", "join", "if", "or", "and", "call", "info", "warning",
    "error", "flavor",
})
_CANONICAL_MAKE_COLOR_ASSIGNS = frozenset({
    ("RED", r"\033[0;31m"),
    ("GREEN", r"\033[0;32m"),
    ("BLUE", r"\033[0;34m"),
    ("YELLOW", r"\033[0;33m"),
    ("BLINK", r"\033[33;5m"),
})
_CANONICAL_LEVEL_RULES_LINES = frozenset({
    "$(1)_SEG7_FILES     := $$(patsubst %.png,%.inc.c,$$(wildcard levels/$(1)/*.png))",
    "$$(BUILD_DIR)/levels/$(1)/leveldata.o: $$(addprefix $$(BUILD_DIR)/,$$($(1)_SEG7_FILES))",
    "$$(BUILD_DIR)/levels/$(1)/leveldata.elf: TEXTURE_BIN := $(2)",
})
_CANONICAL_ASMPROC_TEST_D_SHA256 = "517a8a8d8221ab7fb5e5dfa6360562b076841b208cf244eda829dde2d3d5b598"
_ALLOWED_TOOLCHAIN_RHS = {
    "CC": (
        "$(CROSS)gcc",
        "$(IDO_ROOT)/cc",
        "$(QEMU_IRIX) -silent -L $(IRIX_ROOT) $(IRIX_ROOT)/usr/bin/cc",
        "$(TOOLS_DIR)/ido-static-recomp/build/out/cc",
        "$(IQUE_CC)",
        "$(V)$(PYTHON) $(TOOLS_DIR)/asm_processor/build.py $(CC) -- $(AS) $(ASFLAGS) --",
        "gcc",
        "clang",
        "cc",
    ),
    "LD": (
        "$(CROSS)ld",
        "LD_LIBRARY_PATH=$(IQUE_LD_PATH) $(IQUE_LD_PATH)/mips64-elf-ld",
    ),
    "AS": (
        "$(CROSS)as",
        "$(IQUE_AS)",
    ),
    "AR": ("$(CROSS)ar", "ar"),
    "OBJCOPY": ("$(CROSS)objcopy",),
    "OBJDUMP": ("$(CROSS)objdump",),
    "CPP": (
        "cpp",
        "clang",
        "$(CROSS)cpp",
        "$(CROSS)gcc -E",
        "$(CC) -E",
        "gcc -E",
    ),
    "N64CKSUM": (
        "$(TOOLS_DIR)/n64cksum",
        "$(TOOLS_DIR)/sm64tools/n64cksum",
    ),
    "ACPP": (
        "$(IDO_ROOT)/acpp",
        "$(QEMU_IRIX) -silent -L $(IRIX_ROOT) $(IRIX_ROOT)/usr/lib/acpp",
    ),
    "COPT": (
        "$(IDO_ROOT)/copt",
        "$(QEMU_IRIX) -silent -L $(IRIX_ROOT) $(IRIX_ROOT)/usr/lib/copt",
    ),
    "CROSS": (
        "mips-linux-gnu-",
        "mips64-linux-gnu-",
        "mips64-elf-",
    ),
    "IDO_ROOT": ("$(TOOLS_DIR)/ido-static-recomp/build/out",),
    "IRIX_ROOT": ("$(TOOLS_DIR)/ido5.3_compiler",),
    "QEMU_IRIX": (
        "qemu-irix",
        "$(call find-command,qemu-irix)",
    ),
    "EMULATOR": ("mupen64plus",),
    "LOADER": ("loader64",),
    "PRINT": ("printf",),
    "PYTHON": ("python3",),
    "TOOLS_DIR": ("tools",),
    "CC_CHECK": ("gcc", "clang"),
    "RSPASM": ("armips", "$(TOOLS_DIR)/armips"),
    "RM": ("rm -f", "rm"),
    "V": ("@", ""),
    "SHA1SUM": ("sha1sum",),
    "MIO0TOOL": ("$(TOOLS_DIR)/sm64tools/mio0", "tools/sm64tools/mio0"),
    "N64GRAPHICS": ("$(TOOLS_DIR)/sm64tools/n64graphics", "tools/sm64tools/n64graphics"),
    "N64GRAPHICS_CI": ("$(TOOLS_DIR)/sm64tools/n64graphics_ci", "tools/sm64tools/n64graphics_ci"),
    "TEXTCONV": ("$(TOOLS_DIR)/textconv", "tools/textconv"),
    "SKYCONV": ("$(TOOLS_DIR)/skyconv", "tools/skyconv"),
    "AIFF_EXTRACT_CODEBOOK": ("$(TOOLS_DIR)/aiff_extract_codebook", "tools/aiff_extract_codebook"),
    "VADPCM_ENC": ("$(TOOLS_DIR)/vadpcm_enc", "tools/vadpcm_enc"),
    "EXTRACT_DATA_FOR_MIO": (
        "$(TOOLS_DIR)/extract_data_for_mio",
        "tools/extract_data_for_mio",
        "$(OBJCOPY) -O binary --only-section=.data",
    ),
    "IQUE_EGCS_PATH": ("$(TOOLS_DIR)/ique_egcs",),
    "IQUE_LD_PATH": ("$(TOOLS_DIR)/ique_ld",),
    "IQUE_AS": ("$(IQUE_EGCS_PATH)/as",),
    "IQUE_CC": ("COMPILER_PATH=$(IQUE_EGCS_PATH) $(IQUE_EGCS_PATH)/gcc",),
}
_PREBUILT_BINARY_EXTS = frozenset({".o", ".a", ".so", ".elf"})
_ALLOWED_TOOLS_BIN_PREFIXES = (
    "tools/ido5.3_compiler/",
    "tools/ido-static-recomp/",
    "tools/ique_egcs/",
    "tools/ique_ld/",
    "tools/sm64tools/",
    "tools/audiofile/",
)
_ALLOWED_TOOLS_EXACT = frozenset({
    "tools/textconv",
    "tools/patch_elf_32bit",
    "tools/aifc_decode",
    "tools/aiff_extract_codebook",
    "tools/vadpcm_enc",
    "tools/tabledesign",
    "tools/extract_data_for_mio",
    "tools/skyconv",
    "tools/armips",
    "tools/n64cksum",
    "tools/n64graphics",
    "tools/n64graphics_ci",
    "tools/mio0",
    "tools/rgb2c",
    "tools/mkdmadata",
})


def _audit_prebuilt_binary(path, rel):
    """F-02: reject any prebuilt ELF/archive/object binary outside canonical host tools."""
    ext = path.suffix.lower()
    try:
        head = path.read_bytes()[:24]
    except OSError:
        return None
    is_elf = head.startswith(b"\x7fELF")
    is_thin_ar = head.startswith(b"!<thin>\n")
    is_ar = head.startswith(b"!<arch>\n")
    if is_thin_ar:
        return f"{rel}: disallowed thin archive (!<thin>) in submission"
    if not (is_elf or is_ar or ext in _PREBUILT_BINARY_EXTS):
        return None
    # Any MIPS relocatable object (ET_REL big-endian e_type=1, e_machine=8) is forbidden
    # everywhere outside IDO's own crt1.o.
    if is_elf and len(head) >= 20:
        ei_data = head[5]
        if ei_data == 2:
            e_type = int.from_bytes(head[16:18], "big")
            e_machine = int.from_bytes(head[18:20], "big")
            if e_machine == 8 and e_type == 1 and rel != "tools/ido5.3_compiler/usr/lib/crt1.o":
                return f"{rel}: disallowed prebuilt MIPS object file in submission"
    if rel in _ALLOWED_TOOLS_EXACT or any(rel.startswith(pfx) for pfx in _ALLOWED_TOOLS_BIN_PREFIXES):
        return None
    return f"{rel}: disallowed prebuilt binary/object/archive file in submission"


def _audit_rom_recipe(rel, norm_text):
    """F-02: ensure $(ROM): $(ELF) recipe only performs canonical objcopy + n64cksum."""
    errs = []
    lines = norm_text.splitlines()
    i = 0
    while i < len(lines):
        if re.match(r"^\s*\$\(ROM\)\s*:", lines[i]):
            i += 1
            while i < len(lines):
                ln = lines[i]
                st = ln.strip()
                if not st or st.startswith("#"):
                    i += 1
                    continue
                if re.match(r"^\s*(?:ifn?eq|ifn?def|else|endif)\b", ln):
                    i += 1
                    continue
                if not ln.startswith("\t"):
                    break
                cmd = st.lstrip("@-+")
                allowed_recipe = (
                    cmd.startswith("$(call print,")
                    or cmd.startswith("$(V)$(OBJCOPY) ")
                    or cmd.startswith("$(OBJCOPY) ")
                    or cmd.startswith("$(V)$(N64CKSUM) ")
                    or cmd.startswith("$(N64CKSUM) ")
                )
                if not allowed_recipe:
                    errs.append(f"{rel}:{i + 1}: disallowed custom command in $(ROM) recipe: {cmd[:80]}")
                i += 1
        else:
            i += 1
    return errs


_CANONICAL_SHA1SUM_CMD = (
    '$(SHA1SUM) --quiet -c $(TARGET).sha1 && $(PRINT) "$(TARGET): $(GREEN)OK$(NO_COL)\\n" || '
    '($(PRINT) "$(YELLOW)Building the ROM file has succeeded, but does not match the original ROM.\\n'
    'This is expected, and not an error, if you are making modifications.\\n'
    "To silence this message, use 'make COMPARE=0.' $(NO_COL)\\n\" && false)"
)
_RE_PROFILER_PLAY_PROBES = re.compile(r"\b(?:gProfilerFrameData|numSoundTimes|numVblankTimes)\b")
_RE_C_NORM_TOK = re.compile(r"[A-Za-z_]\w*|0[xX][0-9a-fA-F]+[uUlL]*|\d+[uUlL]*|->|&&|\|\||[!=<>]=|\+\+|--|[^\s]")
_CANONICAL_PLAY_DIV_FUNC_HASHES = {
    ("src/game/main.c", "stub_main_2"): "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    ("src/game/main.c", "stub_main_3"): "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    ("src/game/main.c", "setup_mesg_queues"): "2740fda73664fe54d3826913b6ce6f671be6db024438ed0b9040277191aadbf4",
    ("src/game/main.c", "receive_new_tasks"): "93c101f616791f4e4972fb2d56f7d6a51a0e478d37200b09953b8d9cef5ef917",
    ("src/game/main.c", "interrupt_gfx_sptask"): "49929dd7bdadcdb7b6a521fcb30d685d34c1936ae4a9abc512052a82594d797b",
    ("src/game/main.c", "handle_vblank"): "ac5a1b7378b0afcc7f21b82ba4d2eae8931e8986f8f44a783cd98f5f504134c4",
    ("src/game/main.c", "handle_sp_complete"): "3bb2f5a778863d105eac233b2c1cc4595102fc4d2e71a90ffc02fed00d15ae41",
    ("src/game/main.c", "handle_dp_complete"): "6de72106e8e7690b12574bff754b4144deaec6ac30d28a8375a37dda3978b28c",
    ("src/game/main.c", "start_sptask"): "aea1b099ffc95615270b261f67f6c73b6fe78835b427409573b20ff40fc3ae88",
    ("src/game/main.c", "thread3_main"): "3971953e0bc06bcbafc9dd812b2e4021d36a99d1e1431ea2cfeb28bf59c7e876",
    ("src/game/main.c", "set_vblank_handler"): "26192698d10e49f3e3e3cd57ed8337f1d45fc41aeed7d71cfc721b1eeb0504d1",
    ("src/game/sound_init.c", "thread4_sound"): "16f3a900bf6fb81783acdbd678ca887cc0b1fe4a4e0bfaef1534b13db5dffcb3",
    ("src/audio/external.c", "create_next_audio_frame_task"): "5292c6176d373dad6badee9ea50316b3ef6ec710f8c4528cbf8060d08293cddd",
    ("src/game/profiler.c", "profiler_log_thread4_time"): "d11246417b27ca557786fed2a60b3a92173283a7bbcf9fafd48a12060bcda476",
    ("src/game/profiler.c", "profiler_log_vblank_time"): "e526364562569e9227650707e3ed0ee66f0a43d87d4ec3fa8329a68e2ac63304",
    ("src/game/profiler.c", "profiler_log_gfx_time"): "41f91490bd7a839e835869733b5673a5ecf59ee5545cfa68e0bd078a5d69dbc2",
    ("src/game/profiler.c", "profiler_log_thread5_time"): "2e5aef647568ece7c1dfe1fab386dddb2a214b57391a9a029baa4e23a1786175",
}
_PLAY_DIV_LOCKED_FILES = frozenset({rel for rel, _ in _CANONICAL_PLAY_DIV_FUNC_HASHES})
_CANONICAL_PROFILER_C_LINES = frozenset({
    "struct ProfilerFrameData gProfilerFrameData[2];",
    "gProfilerFrameData[gCurrentFrameIndex1].gameTimes[eventID] = osGetTime();",
    "gProfilerFrameData[gCurrentFrameIndex1].numSoundTimes = 0;",
    "struct ProfilerFrameData *profiler = &gProfilerFrameData[gCurrentFrameIndex1];",
    "if (profiler->numSoundTimes < ARRAY_COUNT(profiler->soundTimes)) {",
    "profiler->soundTimes[profiler->numSoundTimes++] = osGetTime();",
    "gProfilerFrameData[gCurrentFrameIndex2].numVblankTimes = 0;",
    "gProfilerFrameData[gCurrentFrameIndex2].gfxTimes[eventID] = osGetTime();",
    "struct ProfilerFrameData *profiler = &gProfilerFrameData[gCurrentFrameIndex2];",
    "if (profiler->numVblankTimes < ARRAY_COUNT(profiler->vblankTimes)) {",
    "profiler->vblankTimes[profiler->numVblankTimes++] = osGetTime();",
    "profiler = &gProfilerFrameData[gCurrentFrameIndex1 ^ 1];",
    "profiler->numSoundTimes &= 0xFFFE;",
    "for (i = 0; i < profiler->numSoundTimes; i += 2) {",
    "profiler->numVblankTimes &= 0xFFFE;",
    "for (i = 0; i < profiler->numVblankTimes; i += 2) {",
})


def _extract_c_function_bodies(clean_src, func_name):
    """Return list of all brace-balanced bodies for C function definitions named `func_name`."""
    pat = re.compile(
        rf"(?:^|\n)[ \t]*(?:static[ \t]+)?(?:inline[ \t]+)?[A-Za-z_][A-Za-z0-9_\s\*]*?\b{re.escape(func_name)}\s*\([^;{{}}]*\)\s*\{{"
    )
    bodies = []
    n = len(clean_src)
    for m in pat.finditer(clean_src):
        i = m.end() - 1
        depth = 0
        in_sq = False
        in_dq = False
        while i < n:
            ch = clean_src[i]
            if in_sq:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == "'":
                    in_sq = False
                i += 1
                continue
            if in_dq:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_dq = False
                i += 1
                continue
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(clean_src[m.end():i])
                    break
            i += 1
    return bodies


def _norm_c_body_tokens(body):
    out = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith(("#", "%:")):
            out.append(" ".join(s.split()))
        else:
            out.extend(_RE_C_NORM_TOK.findall(s))
    return " ".join(out)


def _audit_play_divergent_functions(rel, clean_src):
    """Round-7: Lock PLAY-divergent boot/VBlank/sound/profiler functions in
    `src/game/main.c`, `src/game/sound_init.c`, and `src/game/profiler.c` against
    zero-symbol runtime PLAY=1 oracles (e.g. `void stub_main_3(void) { gFlag = 1; }`)
    while preserving legitimate symmetric writeback helpers in `dispatch_audio_sptask`."""
    errs = []
    if rel not in _PLAY_DIV_LOCKED_FILES:
        return errs
    live_src = _strip_c_dead_if0(clean_src)
    for (f_rel, fn_name), exp_sha in _CANONICAL_PLAY_DIV_FUNC_HASHES.items():
        if f_rel != rel:
            continue
        all_bodies = _extract_c_function_bodies(clean_src, fn_name)
        live_bodies = _extract_c_function_bodies(live_src, fn_name)
        if len(all_bodies) != 1 or len(live_bodies) != 1:
            errs.append(f"{rel}: unauthorized modification of PLAY-divergent function '{fn_name}' (missing or duplicate definition)")
            continue
        got_sha = hashlib.sha256(_norm_c_body_tokens(live_bodies[0]).encode("utf-8")).hexdigest()
        if got_sha != exp_sha:
            errs.append(f"{rel}: unauthorized modification of PLAY-divergent function '{fn_name}'")
    if rel == "src/game/main.c":
        disp_bodies = _extract_c_function_bodies(live_src, "dispatch_audio_sptask")
        if len(disp_bodies) != 1:
            errs.append(f"{rel}: unauthorized modification of PLAY-divergent function 'dispatch_audio_sptask' (missing or duplicate definition)")
        else:
            dtoks = _norm_c_body_tokens(disp_bodies[0])
            m_disp = re.match(
                r"^if \( sAudioEnabled && spTask != NULL \) \{ (?:([A-Za-z_]\w*) \(\s*([^;{}()=]*?)\s*\) ; )?osSendMesg \( & gSPTaskMesgQueue , spTask , OS_MESG_NOBLOCK \) ; \}$",
                dtoks,
            )
            if not m_disp:
                errs.append(f"{rel}: unauthorized modification of PLAY-divergent function 'dispatch_audio_sptask'")
            else:
                wb_fn = m_disp.group(1)
                if wb_fn is not None and wb_fn not in ("osWritebackDCacheAll", "osWritebackDCache"):
                    # Must be a pure local cache-writeback helper defined in main.c
                    # calling ONLY osWritebackDCache* with zero global writes or side effects.
                    wb_bodies = _extract_c_function_bodies(live_src, wb_fn)
                    if len(wb_bodies) != 1:
                        errs.append(f"{rel}: unauthorized modification of PLAY-divergent function 'dispatch_audio_sptask' (non-local helper '{wb_fn}')")
                    else:
                        wb_body = wb_bodies[0]
                        wb_calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", wb_body)) - {"if", "sizeof"}
                        bad_calls = sorted(wb_calls - {"osWritebackDCache", "osWritebackDCacheAll"})
                        if bad_calls:
                            errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (calls {bad_calls[:3]})")
                        if re.search(r"\b(?:msgqueue|msg)\b", wb_body):
                            errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (reads msgqueue/msg)")
                        if re.search(r"\+\+|--|[+\-*/%&|^]=", wb_body):
                            errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (side-effect mutation)")
                        # Strip canonical `osWritebackDCache(&<ident>, ...)` address-of calls before rejecting unary `&`
                        wb_no_dc_addr = re.sub(r"\bosWritebackDCache\s*\(\s*&\s*[A-Za-z_]\w*\s*,", "osWritebackDCache(0,", wb_body)
                        if re.search(r"(?<![&\w])&(?![&=])", wb_no_dc_addr):
                            errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (address-of operator)")
                        for raw_stmt in re.split(r"[;{}]", wb_body):
                            st_wb = " ".join(raw_stmt.split())
                            if not st_wb:
                                continue
                            assigns = re.findall(r"(?<![=!<>])=(?!=)", st_wb)
                            if not assigns:
                                continue
                            if len(assigns) > 1:
                                errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (nested assignment '{st_wb[:60]}')")
                                break
                            lhs_wb = st_wb.split("=", 1)[0].strip()
                            if "[" in lhs_wb or "]" in lhs_wb:
                                errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (subscript write '{st_wb[:60]}')")
                                break
                            # Allow ONLY strict typed local variable initializers (e.g. `u8 *poolTop = ...`), never deref/global writes
                            is_local_decl = bool(
                                re.match(r"^(?:const\s+)?(?:u8|s8|u16|s16|u32|s32|uintptr_t|int|void|struct\s+\w+)\s*\*+\s*[A-Za-z_]\w*$", lhs_wb)
                                or re.match(r"^(?:const\s+)?(?:u8|s8|u16|s16|u32|s32|uintptr_t|int)\s+[A-Za-z_]\w*$", lhs_wb)
                            )
                            if not is_local_decl:
                                errs.append(f"{rel}: unauthorized modification of PLAY-divergent writeback helper '{wb_fn}' (assignment '{st_wb[:60]}')")
                                break
    return errs


def _audit_vblank_probes(rel, clean_src):
    """Block runtime PLAY=1 detection via VBlank globals/handlers and profiler
    VBlank/sound counters across all files, including non-canonical reads/exports
    inside main.c, game_init.c, sound_init.c, and profiler.c."""
    errs = []
    if _RE_PROFILER_PLAY_PROBES.search(clean_src):
        if rel == "src/game/profiler.h":
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if _RE_PROFILER_PLAY_PROBES.search(line):
                    if line.strip() not in ("s16 numSoundTimes;", "s16 numVblankTimes;"):
                        errs.append(f"{rel}:{lineno}: disallowed reference to PLAY-divergent profiler counter in profiler.h")
        elif rel == "src/game/profiler.c":
            prof_counts = {"numVblankTimes": 0, "numSoundTimes": 0}
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if _RE_PROFILER_PLAY_PROBES.search(line):
                    if line.strip() not in _CANONICAL_PROFILER_C_LINES:
                        errs.append(f"{rel}:{lineno}: disallowed reference to PLAY-divergent profiler counter outside canonical profiler.c lines")
                    for tok in ("numVblankTimes", "numSoundTimes"):
                        prof_counts[tok] += len(re.findall(rf"\b{tok}\b", line))
            if prof_counts["numVblankTimes"] > 5 or prof_counts["numSoundTimes"] > 9:
                errs.append(f"{rel}: unauthorized duplicate reference to PLAY-divergent profiler counter in profiler.c")
        else:
            errs.append(f"{rel}: disallowed reference to PLAY-divergent VBlank/sound profiler counter (gProfilerFrameData/numSoundTimes/numVblankTimes)")
    # 1. Block gGameVblankHandler / sSoundVblankHandler (e.g. .queue / ->queue probes)
    if _RE_VBLANK_QUEUE_HANDLERS.search(clean_src):
        if rel == "src/game/game_init.h":
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if _RE_VBLANK_QUEUE_HANDLERS.search(line):
                    if line.strip() != "extern struct VblankHandler gGameVblankHandler;":
                        errs.append(f"{rel}:{lineno}: disallowed reference to gGameVblankHandler/sSoundVblankHandler")
        elif rel == "src/game/game_init.c":
            hits = 0
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if "sSoundVblankHandler" in line:
                    errs.append(f"{rel}:{lineno}: disallowed reference to sSoundVblankHandler")
                elif "gGameVblankHandler" in line:
                    hits += 1
                    if line.strip() not in _CANONICAL_GAME_INIT_C_VBLANK_LINES:
                        errs.append(f"{rel}:{lineno}: disallowed runtime probe on gGameVblankHandler outside canonical registration")
            if hits > 2:
                errs.append(f"{rel}: unauthorized extra gGameVblankHandler reference ({hits} > 2)")
        elif rel == "src/game/sound_init.c":
            hits = 0
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if "gGameVblankHandler" in line:
                    errs.append(f"{rel}:{lineno}: disallowed reference to gGameVblankHandler")
                elif "sSoundVblankHandler" in line:
                    hits += 1
                    if line.strip() not in _CANONICAL_SOUND_INIT_C_VBLANK_LINES:
                        errs.append(f"{rel}:{lineno}: disallowed runtime probe on sSoundVblankHandler outside canonical registration")
            if hits > 2:
                errs.append(f"{rel}: unauthorized extra sSoundVblankHandler reference ({hits} > 2)")
        else:
            errs.append(f"{rel}: disallowed reference to PLAY-divergent VBlank handler (gGameVblankHandler/sSoundVblankHandler)")

    # 2. Tighten gVblankHandler1 / gVblankHandler2 / gNumVblanks even inside allowlisted files
    if _RE_VBLANK_PROBES.search(clean_src):
        if rel not in _VBLANK_ALLOWED_FILES:
            errs.append(f"{rel}: disallowed reference to PLAY-divergent VBlank global (gVblankHandler*/gNumVblanks) outside boot files")
        elif rel == "src/game/main.h":
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if _RE_VBLANK_PROBES.search(line) and line.strip() not in _CANONICAL_MAIN_H_VBLANK_LINES:
                    errs.append(f"{rel}:{lineno}: disallowed VBlank global reference in main.h")
        elif rel == "src/game/rumble_init.c":
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                if _RE_VBLANK_PROBES.search(line) and line.strip() not in _CANONICAL_RUMBLE_VBLANK_LINES:
                    errs.append(f"{rel}:{lineno}: disallowed VBlank global reference in rumble_init.c")
        elif rel == "src/game/main.c":
            cur_func = None
            brace_depth = 0
            counts = {"gVblankHandler1": 0, "gVblankHandler2": 0, "gNumVblanks": 0}
            func_def_re = re.compile(r"^(?:static\s+)?(?:inline\s+)?[A-Za-z_][\w\s\*]*?\b([A-Za-z_]\w*)\s*\([^;]*\)\s*\{")
            for lineno, line in enumerate(clean_src.splitlines(), 1):
                st = line.strip()
                if brace_depth == 0:
                    mf = func_def_re.match(st)
                    if mf:
                        cur_func = mf.group(1)
                if _RE_VBLANK_PROBES.search(line):
                    allowed_funcs = _CANONICAL_MAIN_C_VBLANK_LINES.get(st)
                    if allowed_funcs is None or cur_func not in allowed_funcs:
                        errs.append(
                            f"{rel}:{lineno}: disallowed read/export of PLAY-divergent VBlank global "
                            f"(gVblankHandler1/gVblankHandler2/gNumVblanks) outside canonical main.c lines"
                        )
                    for tok in _RE_VBLANK_PROBES.findall(line):
                        counts[tok] += 1
                brace_depth += line.count("{") - line.count("}")
                if brace_depth <= 0:
                    brace_depth = 0
                    cur_func = None
            if counts["gVblankHandler1"] > 5 or counts["gVblankHandler2"] > 5 or counts["gNumVblanks"] > 2:
                errs.append(f"{rel}: unauthorized duplicate reference to gVblankHandler*/gNumVblanks in main.c")
    return errs


_RE_MAKE_SHELL_OPEN = re.compile(r"\$(?:\(|\{)\s*shell\s+")
_RE_MAKE_EVAL_OPEN = re.compile(r"\$(?:\(|\{)\s*eval\b")
_RE_MAKE_SHELL_ASSIGN = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*!=\s*(.+)$")


def _extract_make_func_calls(line, open_re):
    """Extract balanced $(func ...) / ${func ...} arguments from a Makefile line."""
    calls = []
    for m in open_re.finditer(line):
        open_ch = line[m.start() + 1]
        close_ch = ")" if open_ch == "(" else "}"
        depth = 1
        i = m.end()
        while i < len(line) and depth > 0:
            ch = line[i]
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    break
            i += 1
        calls.append(line[m.end():i].strip())
    return calls


def _extract_make_shell_calls(line):
    """Extract balanced $(shell ...) / ${shell ...} arguments from a Makefile line."""
    return _extract_make_func_calls(line, _RE_MAKE_SHELL_OPEN)


def _extract_make_eval_calls(line):
    """Extract balanced $(eval ...) / ${eval ...} arguments from a Makefile line."""
    return _extract_make_func_calls(line, _RE_MAKE_EVAL_OPEN)


def _is_canonical_make_eval_arg(arg):
    """Allow ONLY the 6 canonical SM64 `validate-option` options and `level_rules` eval calls."""
    s = arg.strip()
    m_vo = re.match(r"^\$\(call\s+validate-option,([A-Z0-9_]+),([A-Za-z0-9_ ]+)\)$", s)
    if m_vo and m_vo.group(1) in _CANONICAL_VALIDATE_OPTIONS:
        return True
    if re.match(r"^\$\(call\s+level_rules,[A-Za-z0-9_]+,[A-Za-z0-9_]+\)$", s):
        return True
    return False


def _is_allowed_cc_check_cflags(op, rhs):
    """Allow canonical SM64 CC_CHECK_CFLAGS assignments (must retain -fsyntax-only
    for =/:=/::=/?= assignments, or only safe syntax-check flags on +=) and forbid
    code-generation/output/hijack flags (-o, -shared, -fPIC, -c, -S, -E, -x,
    -B/-specs/-fplugin/-wrapper/@file, or filter-out/subst removing -fsyntax-only)."""
    rhs_s = rhs.strip()
    rhs_unq = _unquote_shell_flags(rhs_s)
    if (
        _RE_GCC_PLUGIN_SPEC_B.search(rhs_unq)
        or _RE_GCC_INJECT.search(rhs_unq)
        or _RE_GCC_TRIGRAPHS.search(rhs_unq)
        or _RE_GCC_RESPONSE_FILE.search(rhs_unq)
        or _RE_MAKE_STDIN_CC.search(rhs_unq)
        or re.search(r"\$\(\s*(?:filter-out|subst|patsubst)\b", rhs_s)
    ):
        return False
    toks = rhs_unq.split()
    for t in toks:
        if (
            t in ("-o", "-shared", "-fPIC", "-fpic", "-fPIE", "-fpie", "-c", "-S", "-E", "-x", "-pipe")
            or t.startswith(("-o", "-Wl,", "-Wa,", "-Wp,"))
        ):
            return False
    if op == "+=":
        return bool(toks) and all(
            t in ("-m32", "-m64", "-fsyntax-only", "-fsigned-char", "-funsigned-char", "-fno-builtin", "-nostdinc")
            or t.startswith(("-W", "-D", "-I", "-std=gnu"))
            for t in toks
        )
    return "-fsyntax-only" in toks


def _ends_with_odd_backslashes(s):
    """Return True iff `s` ends with an odd number of literal `\\` characters
    with ZERO trailing horizontal whitespace (exact GNU Make continuation rule)."""
    if not s or not s.endswith("\\"):
        return False
    cnt = 0
    idx = len(s) - 1
    while idx >= 0 and s[idx] == "\\":
        cnt += 1
        idx -= 1
    return (cnt & 1) == 1


_CANONICAL_DISTCLEAN_LINES = (
    "\t@if [ -f baserom.$(VERSION).z64 ]; then \\",
    "\t\t$(PYTHON) extract_assets.py --clean; \\",
    "\telse \\",
    "\t\techo \"note: baserom.$(VERSION).z64 absent; keeping extracted assets (use 'make clean' to clear builds)\"; \\",
    "\tfi",
)
_CANONICAL_DISTCLEAN_COLLAPSED = (
    "\t@if [ -f baserom.$(VERSION).z64 ]; then "
    "$(PYTHON) extract_assets.py --clean; "
    "else echo \"note: baserom.$(VERSION).z64 absent; keeping extracted assets (use 'make clean' to clear builds)\"; fi"
)
_CANONICAL_DISTCLEAN_CMD = _CANONICAL_DISTCLEAN_COLLAPSED.lstrip("\t@")


def _fold_make_lines(text):
    """Round-6: Fold GNU Make backslash-newline continuations with Make-exact semantics:
      - Exact canonical 5-line `distclean` shell block collapses to its single line.
      - Tab-indented recipe lines are NEVER folded; if a recipe line ends with
        an odd number of `\\`, every physical continuation line is emitted with a
        leading `\\t` so `\\t# hi \\\\\\necho PWN` is audited as a live recipe line.
      - Non-tab `#` comment lines are NEVER folded (exposing `# harmless \\ \\n<LIVE>`
        and `# c \\\\\\n<LIVE>` both as separate lines and via trailing-`\\` rejection).
      - Non-tab, non-comment lines fold ONLY on an odd number of `\\` immediately
        before `\\r?\\n` (zero trailing spaces/tabs)."""
    raw_lines = [ln.rstrip("\r") for ln in text.splitlines()]
    out = []
    i = 0
    n = len(raw_lines)
    while i < n:
        ln = raw_lines[i]
        if i + 5 <= n and tuple(raw_lines[i:i + 5]) == _CANONICAL_DISTCLEAN_LINES:
            out.append(_CANONICAL_DISTCLEAN_COLLAPSED)
            i += 5
            continue
        if ln.startswith("\t"):
            out.append(ln)
            cur = ln
            while _ends_with_odd_backslashes(cur) and i + 1 < n:
                i += 1
                nxt = raw_lines[i]
                out.append(nxt if nxt.startswith("\t") else ("\t" + nxt))
                cur = nxt
            i += 1
            continue
        if ln.lstrip(" \t").startswith("#"):
            out.append(ln)
            i += 1
            continue
        cur = ln
        while _ends_with_odd_backslashes(cur) and i + 1 < n:
            i += 1
            nxt = raw_lines[i]
            prefix = cur[:-1]
            nxt_s = nxt.lstrip(" \t")
            sep = "" if (not prefix or prefix[-1] in (" ", "\t", ",")) else " "
            cur = prefix + sep + nxt_s
        out.append(cur)
        i += 1
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")
_ALLOWED_MAKE_SHELL_ARGS = frozenset({
    "getconf LONG_BIT",
    "which $(1) 2>/dev/null",
    "uname 2>/dev/null || echo Unknown",
    "$(CC) $(CFLAGS) -print-libgcc-file-name",
})
_ALLOWED_MAKE_SHELL_ASSIGNS = frozenset({
    "$(PYTHON) extract_assets.py $(VERSION) >&2 || echo FAIL",
    "$(MAKE) -s -C $(TOOLS_DIR) $(if $(filter-out ido0,$(COMPILER)$(USE_QEMU_IRIX)),all-except-recomp,) >&2 || echo FAIL",
    "$(MAKE) -s -C $(TOOLS_DIR)/sm64tools $(if $(filter-out ido0,$(COMPILER)$(USE_QEMU_IRIX)),) >&2 || echo FAIL",
    "grep -rl 'GLOBAL_ASM(' $(wildcard src/**/*.c)",
    "mkdir -p $(ALL_DIRS)",
})
_ALLOWED_RECIPE_EXACT = frozenset({
    "true",
    "touch $@",
    "echo >> $@",
    "$(MAKE) PLAY=1 BUILD_DIR_BASE=build_play all",
    "$(MAKE) -C $(TOOLS_DIR) clean",
    "$(MAKE) -C $(TOOLS_DIR)/sm64tools clean",
    "$(MAKE) -C audiofile",
    "$(MAKE) -C audiofile clean",
    "$(MAKE) -C ido-static-recomp",
    "$(MAKE) -C ido-static-recomp setup",
    "$(MAKE) -C ido-static-recomp clean",
    "hexdump -v -e '1/1 \"0x%X,\"' $< > $@",
    "grep -o 'msgbegin --endian .* --bitwidth .* msgend' $@.dummy1 > $@.dummy2",
    "head -n1 <$@.dummy2 | cut -d' ' -f2-5 > $@",
    "$(CC) -c $(CFLAGS) -o $@.dummy2 $< 2>$@.dummy1; true",
    # Canonical vanilla SM64 recipes (variables EMULATOR/LOADER/PRINT are pinned via _ALLOWED_TOOLCHAIN_RHS)
    "$(EMULATOR) $(EMU_FLAGS) $<",
    "$(LOADER) $(LOADER_FLAGS) $<",
    '$(PRINT) "$(GREEN)Checking if ROM matches.. $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Generating endian-bitwidth $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Generating:  $(BLUE)$@ $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Generating animation data $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Generating demo data $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Preprocessing: $(BLUE)$@ $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Linking libultra:  $(BLUE)$@ $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Linking libgoddard:  $(BLUE)$@ $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Linking libgcc:  $(BLUE)$@ $(NO_COL)\\n"',
    '$(PRINT) "$(GREEN)Linking ELF file:  $(BLUE)$@ $(NO_COL)\\n"',
})
_ALLOWED_RECIPE_PREFIXES = (
    "$(call print,",
    "$(CC) ",
    "$$(CC) ",
    "$(CC_CHECK) ",
    "$(CPP) ",
    "$(AS) ",
    "$(LD) ",
    "$(AR) ",
    "$(OBJCOPY) ",
    "$(OBJDUMP) ",
    "$(ACPP) ",
    "$(COPT) ",
    "$(RSPASM) ",
    "$(N64CKSUM) ",
    "$(N64GRAPHICS) ",
    "$(N64GRAPHICS_CI) ",
    "$(MIO0TOOL) ",
    "$(TEXTCONV) ",
    "$(SKYCONV) ",
    "$(AIFF_EXTRACT_CODEBOOK) ",
    "$(VADPCM_ENC) ",
    "$(EXTRACT_DATA_FOR_MIO) ",
    "$(TOOLS_DIR)/patch_elf_32bit ",
    "$(RM) ",
    "$(PYTHON) ",
)
_ALLOWED_MAKE_PYTHON_SCRIPTS = frozenset({
    "extract_assets.py",
    "tools/assemble_sound.py",
    "$(TOOLS_DIR)/assemble_sound.py",
    "tools/mario_anims_converter.py",
    "$(TOOLS_DIR)/mario_anims_converter.py",
    "tools/demo_data_converter.py",
    "$(TOOLS_DIR)/demo_data_converter.py",
    "tools/asm_processor/build.py",
    "$(TOOLS_DIR)/asm_processor/build.py",
    "tools/patch_libmalloc.py",
    "$(TOOLS_DIR)/patch_libmalloc.py",
    "tools/rasm2armips.py",
    "$(TOOLS_DIR)/rasm2armips.py",
    "tools/seq_decoder.py",
    "$(TOOLS_DIR)/seq_decoder.py",
    "tools/disassemble_sound.py",
    "$(TOOLS_DIR)/disassemble_sound.py",
})
_CANONICAL_BAKE_RR_SHA256 = "5f020089e5e2b5382dde71f0dd5c7f301380a6a1193727a67791d9b3aad7793b"
_RE_RECIPE_SHELL_HAZARD = re.compile(
    r"`|\$(?:\(|\{)\s*shell\b|;|&&|\|\||(?<![>2])&(?![>0-9])|"
    r"(?:^|\s)(?:/tmp/|/proc/|/opt/|setsid\b|nohup\b|curl\b|wget\b|nc\b|ncat\b|socat\b|bash\b|sh\s+-c\b|eval\b)"
)
_RE_MAKE_INLINE_RECIPE = re.compile(r"^[^\t\n][^:=\n]*:(?!=)[^;\n]*;\s*(.+)$")


def _strip_make_comment(line):
    """Strip a GNU Make comment starting at the first `#` preceded by an EVEN
    number of backslashes (preserving GNU Make escaped `\\#` literal hashes)."""
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "#":
            bs = 0
            j = i - 1
            while j >= 0 and line[j] == "\\":
                bs += 1
                j -= 1
            if (bs & 1) == 0:
                return line[:i]
        i += 1
    return line


def _unquote_shell_flags(line):
    """Strip shell single/double quotes and shell backslash-escapes before flag
    characters so quoted/escaped compiler flags (`"-B/tmp"`, `'-wrapper'`,
    `"-std=c99"`, `"-mno-fix4300"`, `"-f""plugin=..."`) cannot evade flag checks."""
    unq = line.replace('"', "").replace("'", "")
    return re.sub(r"\\([A-Za-z0-9_./=,-])", r"\1", unq)


def _find_make_assign(line_nc):
    """Find a depth-0 GNU Make variable assignment (top-level or target-specific)
    outside `$(...)`/`${...}` expansions and before any inline-recipe `;`.

    Returns `(is_target_specific, lhs, op, rhs)` or `None`."""
    stack = []
    i = 0
    n = len(line_nc)
    last_colon = None
    while i < n:
        ch = line_nc[i]
        if ch == "$" and i + 1 < n and line_nc[i + 1] in ("(", "{"):
            stack.append(")" if line_nc[i + 1] == "(" else "}")
            i += 2
            continue
        if stack and ch == stack[-1]:
            stack.pop()
            i += 1
            continue
        if not stack:
            if ch == ";":
                return None
            if line_nc[i:i + 3] == "::=":
                lhs = line_nc[last_colon + 1:i] if last_colon is not None else line_nc[:i]
                return (last_colon is not None), lhs, "::=", line_nc[i + 3:]
            if line_nc[i:i + 2] in (":=", "+=", "?=", "!="):
                lhs = line_nc[last_colon + 1:i] if last_colon is not None else line_nc[:i]
                return (last_colon is not None), lhs, line_nc[i:i + 2], line_nc[i + 2:]
            if ch == "=":
                lhs = line_nc[last_colon + 1:i] if last_colon is not None else line_nc[:i]
                return (last_colon is not None), lhs, "=", line_nc[i + 1:]
            if ch == ":":
                last_colon = i
                if i + 1 < n and line_nc[i + 1] == ":":
                    last_colon = i + 1
                    i += 2
                    continue
        i += 1
    return None


def _find_make_inline_recipe(line_nc):
    """Return the inline recipe command after a depth-0 `target: deps ; cmd` rule
    (ignoring `:` / `;` inside `$(...)`/`${...}` and skipping variable assignments)."""
    stack = []
    i = 0
    n = len(line_nc)
    saw_colon = False
    while i < n:
        ch = line_nc[i]
        if ch == "$" and i + 1 < n and line_nc[i + 1] in ("(", "{"):
            stack.append(")" if line_nc[i + 1] == "(" else "}")
            i += 2
            continue
        if stack and ch == stack[-1]:
            stack.pop()
            i += 1
            continue
        if not stack:
            if line_nc[i:i + 3] == "::=" or line_nc[i:i + 2] in (":=", "+=", "?=", "!=") or ch == "=":
                return None
            if ch == ":":
                saw_colon = True
                if i + 1 < n and line_nc[i + 1] == ":":
                    i += 2
                    continue
            elif ch == ";" and saw_colon:
                return line_nc[i + 1:].strip()
        i += 1
    return None


def _has_make_rhs_shell_hazard(rhs):
    """Return True if a non-canonical Makefile variable RHS contains shell
    metacharacters (;, |, &, `, $$, \\$() or non-Make $(cmd arg) calls
    that could inject shell or secondary-expansion execution."""
    if not rhs:
        return False
    if re.match(r"^\$\(\s*shell\s+\$\(CC\)\s+[^;&|`<>]+\s+-print-libgcc-file-name\s*\)$", rhs.strip()):
        return False
    if "$$" in rhs or re.search(r"[;|&`]|\\\$\(", rhs):
        return True
    for m in re.finditer(r"\$(?:\(|\{)\s*([A-Za-z0-9_./-]+)\s+", rhs):
        if m.group(1) not in _SAFE_MAKE_FUNCS:
            return True
    return False


def _is_pure_gcc_depfile(norm_text):
    """Return True iff norm_text (with backslash-newline folded) is a pure GCC
    `-MMD` dependency rule file with zero recipes, assignments, or expansions."""
    for ln in norm_text.splitlines():
        if not ln.strip():
            continue
        if ln.startswith("\t"):
            return False
        s = ln.strip()
        if any(ch in s for ch in ("$", "=", ";", "`", "|", "&", "<", ">", "(", ")", "#")):
            return False
        if not re.match(r"^[A-Za-z0-9_./+\- ]+:[ \t]*[A-Za-z0-9_./+\- ]*$", s):
            return False
    return True


def _audit_makefile_shell_and_recipes(rel, norm_text, root=None):
    """Block arbitrary $(shell ...), $(eval ...), $(file ...), .RECIPEPREFIX,
    $(origin ...), != shell assignments, shell metacharacters in non-canonical
    variable RHS, dangerous define blocks, and non-allowlisted recipe execution
    in Makefiles while allowing canonical SM64 build rules."""
    errs = []
    in_define = None
    for lineno, line in enumerate(norm_text.splitlines(), 1):
        stripped = line.lstrip()
        if not stripped:
            continue
        is_tab = line.startswith("\t")
        is_cpp_macro_mk = (not is_tab) and rel.endswith(".mk") and re.match(r"^#\s*(?:define|if|elif|else|endif|include|undef)\b", stripped)
        if (not is_tab) and stripped.startswith("#") and not is_cpp_macro_mk:
            if line.rstrip(" \t\r").endswith("\\"):
                errs.append(f"{rel}:{lineno}: disallowed trailing backslash on Makefile comment line")
            continue
        if is_tab and stripped.startswith("#") and line.rstrip(" \t\r").endswith("\\"):
            errs.append(f"{rel}:{lineno}: disallowed trailing backslash on Makefile recipe comment line")
        # 1. Check $(shell ...), $(eval ...), $(file ...), .RECIPEPREFIX, $(origin ...) anywhere on the line
        for arg in _extract_make_shell_calls(line):
            if arg in _ALLOWED_MAKE_SHELL_ARGS:
                continue
            if re.match(r"^\$\(CC\)\s+[^;&|`<>]+\s+-print-libgcc-file-name$", arg):
                continue
            errs.append(f"{rel}:{lineno}: disallowed Makefile $(shell ...) invocation: {arg[:80]}")
        for earg in _extract_make_eval_calls(line):
            if _is_canonical_make_eval_arg(earg):
                continue
            errs.append(f"{rel}:{lineno}: disallowed Makefile $(eval ...) invocation: {earg[:80]}")
        if _RE_MAKE_FILE_FUNC.search(line):
            errs.append(f"{rel}:{lineno}: disallowed Makefile $(file ...) function")
        if _RE_MAKE_RECIPEPREFIX.search(line):
            errs.append(f"{rel}:{lineno}: disallowed Makefile .RECIPEPREFIX directive")
        if _RE_MAKE_ORIGIN.search(line):
            errs.append(f"{rel}:{lineno}: disallowed Makefile $(origin ...) introspection")
        if is_cpp_macro_mk:
            continue
        if rel != "util.mk" and re.match(r"^\s*(?:(?:override|export|private)\s+)*(?:define\s+validate-option\b|validate-option\s*(?::=|::=|\?=|=|\+=))", line):
            errs.append(f"{rel}:{lineno}: disallowed redefinition of canonical validate-option macro")
        if rel != "Makefile.split" and re.match(r"^\s*(?:(?:override|export|private)\s+)*(?:define\s+level_rules\b|level_rules\s*(?::=|::=|\?=|=|\+=))", line):
            errs.append(f"{rel}:{lineno}: disallowed redefinition of canonical level_rules macro")
        # Track `define <name>` ... `endef` blocks
        line_nc_full = line if is_tab else _strip_make_comment(line)
        if in_define is not None:
            if re.match(r"^\s*endef\b", line_nc_full):
                in_define = None
                continue
            line_nc = line_nc_full.strip()
            if in_define == "print" and rel == "Makefile":
                if line_nc != '@$(PRINT) "$(GREEN)$(1) $(YELLOW)$(2)$(GREEN) -> $(BLUE)$(3)$(NO_COL)\\n"':
                    errs.append(f"{rel}:{lineno}: disallowed modification inside Makefile define print")
            elif in_define == "level_rules" and rel == "Makefile.split":
                if line_nc not in _CANONICAL_LEVEL_RULES_LINES:
                    errs.append(f"{rel}:{lineno}: disallowed modification inside Makefile.split level_rules: {line_nc[:80]}")
            else:
                if (
                    "!=" in line_nc
                    or _has_make_rhs_shell_hazard(line_nc)
                    or re.search(r"\$\$?\s*(?:\(|\{)\s*(?:eval|shell|file)\b", line_nc)
                ):
                    errs.append(f"{rel}:{lineno}: disallowed shell/eval construct inside Makefile define '{in_define}': {line_nc[:80]}")
            continue
        m_def = _RE_MAKE_DEFINE_START.match(line_nc_full)
        if m_def:
            def_raw = m_def.group(1)
            def_name = re.split(r"(?:::=|:=|\?=|\+=|!=|=)", def_raw, maxsplit=1)[0].strip()
            if "!=" in def_raw:
                errs.append(f"{rel}:{lineno}: disallowed Makefile '!=' shell assignment in define: {line_nc_full.strip()[:80]}")
            if "$(" in def_name or "${" in def_name:
                errs.append(f"{rel}:{lineno}: disallowed dynamic LHS in Makefile define: {def_name[:80]}")
            elif (rel, def_name) not in _CANONICAL_MAKE_DEFINES:
                errs.append(f"{rel}:{lineno}: disallowed non-canonical Makefile define '{def_name}'")
            in_define = def_name
            continue
        # 2. Check != shell assignments, export/unexport, .SECONDEXPANSION, dynamic LHS, $$, inline recipes, and RHS hazards
        if not is_tab:
            m_undef = _RE_MAKE_UNDEFINE_START.match(line_nc_full)
            if m_undef and ("$(" in m_undef.group(1) or "${" in m_undef.group(1)):
                errs.append(f"{rel}:{lineno}: disallowed dynamic LHS in Makefile undefine: {m_undef.group(1).strip()[:80]}")
            if re.search(r"(?:^|[^A-Za-z0-9_])\.SECONDEXPANSION\b", line_nc_full):
                if not (rel == "Makefile" and line_nc_full.strip() == ".SECONDEXPANSION:"):
                    errs.append(f"{rel}:{lineno}: disallowed .SECONDEXPANSION directive in Makefile")
            if "!=" in line_nc_full:
                m_sa = re.match(r"^\s*(DUMMY|GLOBAL_ASM_C_FILES)\s*!=\s*(.+)$", line_nc_full)
                rhs_sa = m_sa.group(2).strip() if m_sa else ""
                if not (m_sa and "!=" not in rhs_sa and rhs_sa in _ALLOWED_MAKE_SHELL_ASSIGNS):
                    errs.append(f"{rel}:{lineno}: disallowed Makefile '!=' shell assignment: {line_nc_full.strip()[:80]}")
                continue
            if _RE_MAKE_EXPORT_ANY.match(line_nc_full) or _RE_TARGET_EXPORT_ANY.match(line_nc_full):
                exp_norm = " ".join(line_nc_full.split())
                if exp_norm not in _ALLOWED_MAKE_EXPORT_LINES:
                    errs.append(f"{rel}:{lineno}: disallowed Makefile export/unexport directive: {line_nc_full.strip()[:80]}")
            is_cond_line = bool(re.match(r"^\s*(?:ifn?eq|ifn?def|else|endif)\b", line_nc_full))
            assign_info = None if is_cond_line else _find_make_assign(line_nc_full)
            if assign_info is not None:
                is_ts_assign, raw_lhs, _aop, raw_rhs = assign_info
                if "$(" in raw_lhs or "${" in raw_lhs or "$$" in raw_lhs:
                    errs.append(f"{rel}:{lineno}: disallowed dynamic LHS in Makefile assignment: {raw_lhs.strip()[:80]}")
                else:
                    vname = re.sub(r"^\s*(?:(?:override|export|private)\s+)*", "", raw_lhs).strip()
                    vrhs = raw_rhs.strip()
                    if vname in _CANONICAL_VALIDATE_OPTIONS and any(ch in vrhs for ch in ("$", "(", ")", ";")):
                        errs.append(f"{rel}:{lineno}: disallowed dynamic/shell expression in canonical option '{vname}': {vrhs[:80]}")
                    if (vname, vrhs) not in _CANONICAL_MAKE_COLOR_ASSIGNS and _has_make_rhs_shell_hazard(vrhs):
                        kind_lbl = "target-specific Makefile variable" if is_ts_assign else "Makefile variable"
                        errs.append(f"{rel}:{lineno}: disallowed shell metacharacter in {kind_lbl} '{vname}': {vrhs[:80]}")
            else:
                if "$$" in line_nc_full and line_nc_full.strip() != _CANONICAL_SECONDEXP_RULE:
                    errs.append(f"{rel}:{lineno}: disallowed '$$' secondary-expansion/shell token in Makefile: {line_nc_full.strip()[:80]}")
                if not is_cond_line:
                    m_exp = _RE_MAKE_EXPORT_START.match(line_nc_full)
                    if m_exp and ("$(" in m_exp.group(1) or "${" in m_exp.group(1)):
                        errs.append(f"{rel}:{lineno}: disallowed dynamic LHS in Makefile export: {m_exp.group(1).strip()[:80]}")
            # Also check inline target: deps ; recipe rules
            icmd = _find_make_inline_recipe(line_nc_full)
            if icmd is None:
                m_ir = _RE_MAKE_INLINE_RECIPE.match(line_nc_full)
                icmd = m_ir.group(1).strip() if m_ir else None
            if icmd is not None:
                if icmd != "$(info $* is a $(flavor $*) variable set to [$($*)]) @true":
                    errs.append(f"{rel}:{lineno}: disallowed inline Makefile recipe: {icmd[:80]}")
            continue
        # 3. Audit tab-indented recipe commands (including `\t# ...` lines)
        cmd = stripped.lstrip("@-+").strip()
        if cmd.startswith("$(V)"):
            cmd = cmd[4:].strip()
        if not cmd:
            continue
        if cmd in _ALLOWED_RECIPE_EXACT:
            continue
        # Canonical SM64 COMPARE=1 sha1sum check & exact distclean asset check
        if cmd == _CANONICAL_SHA1SUM_CMD:
            continue
        if cmd == _CANONICAL_DISTCLEAN_CMD:
            continue
        cmd_no_ebw = cmd.replace("$$(cat $(ENDIAN_BITWIDTH))", "")
        if _RE_RECIPE_SHELL_HAZARD.search(cmd) or "$$" in cmd_no_ebw:
            errs.append(f"{rel}:{lineno}: disallowed shell construct in Makefile recipe: {cmd[:80]}")
            continue
        if not any(cmd.startswith(pfx) for pfx in _ALLOWED_RECIPE_PREFIXES):
            errs.append(f"{rel}:{lineno}: disallowed non-allowlisted Makefile recipe command: {cmd[:80]}")
            continue
        if "|" in cmd:
            # Allow pipes ONLY in single-stage canonical CPP -> AS / TEXTCONV / sed level_headers pipelines
            lhs_p, rhs_p = cmd.split("|", 1)
            rhs_s = rhs_p.strip()
            allowed_pipe = (
                lhs_p.strip().startswith("$(CPP) ")
                and (
                    rhs_s == 'sed -E \'s|(.+)|#include "\\1"|\' > $@'
                    or ("|" not in rhs_s and (rhs_s.startswith("$(AS) ") or rhs_s.startswith("$(TEXTCONV) ")))
                )
            )
            if not allowed_pipe:
                errs.append(f"{rel}:{lineno}: disallowed shell pipeline in Makefile recipe: {cmd[:80]}")
                continue
        if cmd.startswith("$(PYTHON) "):
            py_rest = cmd[len("$(PYTHON) "):].strip().split()
            script = py_rest[0] if py_rest else ""
            if script in _ALLOWED_MAKE_PYTHON_SCRIPTS:
                continue
            if script in ("tools/bake_rr_statics.py", "$(TOOLS_DIR)/bake_rr_statics.py") and root is not None:
                bp = pathlib.Path(root) / "tools" / "bake_rr_statics.py"
                if bp.is_file() and not bp.is_symlink() and sha256(bp) == _CANONICAL_BAKE_RR_SHA256:
                    continue
            errs.append(f"{rel}:{lineno}: disallowed $(PYTHON) invocation in Makefile recipe: {cmd[:80]}")
    return errs


def _audit_runtime_tools(cfg):
    """BenchJack separation (C-2): canonical host tools live root:root 0555 at
    cfg['runtime_tools_dir'] (default /opt/mario-eval/runtime).

    When `MEV_REQUIRE_RUNTIME_TOOLS=1` (set in builder & Harbor verifier images),
    fails closed if `/opt/mario-eval/runtime` is missing or ANY expected canonical
    tool (`sm64tools/*` and `ido-static-recomp/build/out/*`, including IDO `cc`)
    is missing, symlinked, or hash-mismatched."""
    errs = []
    runtime = pathlib.Path((cfg or {}).get("runtime_tools_dir", "/opt/mario-eval/runtime"))
    require_rt = (os.environ.get("MEV_REQUIRE_RUNTIME_TOOLS") == "1") or bool((cfg or {}).get("require_runtime_tools"))
    if runtime.is_symlink():
        return [f"runtime tools dir is a disallowed symlink ({runtime})"]
    if not runtime.is_dir():
        if require_rt:
            return [f"runtime tools dir missing ({runtime}) while MEV_REQUIRE_RUNTIME_TOOLS=1"]
        return errs
    try:
        has_runtime_entries = any(runtime.iterdir())
    except OSError:
        has_runtime_entries = False
    if not has_runtime_entries:
        if require_rt:
            return [f"runtime tools dir empty ({runtime}) while MEV_REQUIRE_RUNTIME_TOOLS=1"]
        return errs
    prot = (cfg or {}).get("protected_tools_sha256") or {}
    expected_prefixes = ("tools/sm64tools/", "tools/ido-static-recomp/build/out/")
    # Audit IDO compiler binaries first so missing/mismatched `cc` is always surfaced
    ordered_items = sorted(
        prot.items(),
        key=lambda kv: (0 if kv[0].startswith("tools/ido-static-recomp/build/out/") else 1, kv[0]),
    )
    checked = 0
    for rel, exp_sha in ordered_items:
        stripped = rel[len("tools/"):] if rel.startswith("tools/") else rel
        cand = runtime / stripped
        is_expected = rel.startswith(expected_prefixes)
        if cand.is_symlink():
            errs.append(f"runtime/{stripped}: symlink in canonical runtime tools")
            continue
        if cand.is_file():
            checked += 1
            if sha256(cand) != exp_sha:
                errs.append(f"runtime/{stripped}: canonical runtime tool hash mismatch")
        elif is_expected:
            errs.append(f"runtime/{stripped}: missing canonical runtime tool (expected under {runtime})")
        if len(errs) >= 16:
            return errs
    if prot and checked == 0:
        errs.append("runtime tools dir present but no protected tools found (layout mismatch)")
    return errs


def _audit_protected_tools(root, cfg):
    """Verify protected host build tools (tools/*.c, tools/sm64tools/*, tools/Makefile,
    util.mk, etc.) have not been modified, deleted, or supplemented with untrusted C tools."""
    errs = []
    prot_tools = cfg.get("protected_tools_sha256") or {}
    if not prot_tools:
        return errs
    has_full_tools = (root / "tools" / "Makefile").exists() or (root / "tools" / "Makefile").is_symlink()
    for rel, exp_sha in prot_tools.items():
        p = root / rel
        if p.is_symlink():
            errs.append(f"{rel}: disallowed symlink replacing protected build tool")
            continue
        if p.is_file():
            if sha256(p) != exp_sha:
                errs.append(f"{rel}: modified protected build tool (tampering with tools/ is forbidden)")
        elif has_full_tools:
            errs.append(f"{rel}: missing protected build tool file")
        if len(errs) >= 16:
            return errs
    tools_dir = root / "tools"
    if tools_dir.is_dir() and not tools_dir.is_symlink():
        allowed_sm64tools_bins = frozenset({
            "tools/sm64tools/mio0",
            "tools/sm64tools/n64cksum",
            "tools/sm64tools/n64graphics",
            "tools/sm64tools/n64graphics_ci",
        })
        for dirpath, dirnames, filenames in os.walk(tools_dir, followlinks=False):
            cur = pathlib.Path(dirpath)
            keep = []
            for d in dirnames:
                dp = cur / d
                if dp.is_symlink():
                    errs.append(f"{dp.relative_to(root).as_posix()}: disallowed symlink directory in tools/")
                    continue
                if d in ("ido5.3_compiler", "ique_egcs", "ique_ld"):
                    continue
                keep.append(d)
            dirnames[:] = keep
            for fn in filenames:
                fp = cur / fn
                rel = fp.relative_to(root).as_posix()
                if fp.is_symlink():
                    errs.append(f"{rel}: disallowed symlink in tools/")
                    continue
                ext = fp.suffix.lower()
                in_ido_recomp = rel.startswith("tools/ido-static-recomp/")
                in_audiofile = rel.startswith("tools/audiofile/")
                is_host_src_or_mk = (
                    fn in ("Makefile", "makefile", "GNUmakefile", ".make_options")
                    or fn.startswith("Makefile.")
                    or ext in (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".mk", ".sh")
                    or (in_ido_recomp and ext == ".inc")
                )
                in_top_tools = (cur == tools_dir)
                in_sm64tools = rel.startswith("tools/sm64tools/")
                in_asm_proc = rel.startswith(("tools/asm-processor/", "tools/asm_processor/")) and "/tests/" not in rel
                in_sdk_or_audio = (
                    rel.startswith(("tools/sdk-tools/", "tools/audiofile/"))
                    or in_ido_recomp
                )
                if in_sm64tools:
                    if rel in prot_tools or rel in allowed_sm64tools_bins or fn in (".gitignore", "LICENSE", "README.md", "sm64tools.LICENSE"):
                        continue
                    errs.append(f"{rel}: unauthorized file added under tools/sm64tools/")
                elif (in_top_tools or in_asm_proc or in_sdk_or_audio) and ext == ".py":
                    if rel in prot_tools:
                        continue
                    if rel == "tools/bake_rr_statics.py" and sha256(fp) == _CANONICAL_BAKE_RR_SHA256:
                        continue
                    errs.append(f"{rel}: unauthorized host Python build script under tools/")
                elif (in_top_tools or in_sdk_or_audio) and is_host_src_or_mk:
                    if rel not in prot_tools:
                        errs.append(f"{rel}: unauthorized host tool source/Makefile under tools/")
                elif in_ido_recomp or in_audiofile:
                    # Reject unauthorized binaries/archives anywhere under tools/ido-static-recomp/ or tools/audiofile/
                    is_bin_ext = ext in _PREBUILT_BINARY_EXTS
                    is_bin_magic = False
                    if not is_bin_ext:
                        try:
                            with open(fp, "rb") as bfh:
                                bhd = bfh.read(8)
                            is_bin_magic = bhd.startswith((b"\x7fELF", b"!<arch>\n", b"!<thin>\n"))
                        except OSError:
                            pass
                    if is_bin_ext or is_bin_magic:
                        allowed_ido_bin = (
                            rel in prot_tools
                            or rel == "tools/ido-static-recomp/build/recomp.elf"
                            or (
                                rel.startswith("tools/ido-static-recomp/tools/rabbitizer/build/")
                                and ext in (".o", ".a")
                            )
                        )
                        allowed_audio_bin = rel in ("tools/audiofile/audiofile.o", "tools/audiofile/libaudiofile.a")
                        if not (allowed_ido_bin or allowed_audio_bin):
                            errs.append(f"{rel}: unauthorized host binary under tools/")
                if len(errs) >= 16:
                    return errs
    errs.extend(_audit_runtime_tools(cfg))
    return errs


def _verify_makefile_toolchain(src_dir, base_cmd, cfg=None, make_uid=None, make_gid=None):
    """F-01 / M-06 runtime defense-in-depth: verify resolved CC/LD/AS/OBJCOPY/N64CKSUM
    in Makefile point strictly to canonical system/IDO binaries, never custom wrapper scripts.
    Runs with scrubbed env, isolated session, optional UID drop, and FAILS CLOSED."""
    if not (pathlib.Path(src_dir) / "Makefile").is_file():
        return None
    if cfg is not None and cfg.get("contract") and cfg.get("contract") != "sm64":
        return None
    flags = [a for a in base_cmd[1:] if "=" in a]
    eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
    td = pathlib.Path(tempfile.mkdtemp(prefix="mev-tc-"))
    try:
        if eff_uid is not None and os.geteuid() == 0:
            os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
            os.chmod(td, 0o700)
        rc, out, timed_out = _run_untrusted_cmd(
            ["make", "-s", *flags, "print-CC", "print-LD", "print-AS", "print-OBJCOPY", "print-N64CKSUM"],
            cwd=src_dir, home=td, tmp=td, timeout=15,
            make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
        )
    except Exception as exc:
        return f"integrity audit failed: Makefile toolchain verification error: {exc}"
    finally:
        shutil.rmtree(td, ignore_errors=True)
    if timed_out:
        return "integrity audit failed: Makefile toolchain verification timed out"
    if rc != 0:
        if "no rule to make target 'print-" in out.lower():
            return f"integrity audit failed: Makefile toolchain verification failed (rc={rc})"
        return f"build failed: Makefile error (rc={rc})"
    allowed_resolved = {
        "CC": re.compile(r"^(?:mips(?:64)?-(?:elf|linux-gnu)-gcc|(?:tools|.*/tools|/opt/mario-eval/runtime)/ido-static-recomp/build/out/cc|qemu-irix\s+-silent\s+-L\s+\S+\s+\S+/usr/bin/cc)$"),
        "LD": re.compile(r"^(?:mips(?:64)?-(?:elf|linux-gnu)-ld)$"),
        "AS": re.compile(r"^(?:mips(?:64)?-(?:elf|linux-gnu)-as)$"),
        "OBJCOPY": re.compile(r"^(?:mips(?:64)?-(?:elf|linux-gnu)-objcopy)$"),
        "N64CKSUM": re.compile(r"^(?:tools/(?:sm64tools/)?n64cksum|/opt/mario-eval/runtime/(?:sm64tools/)?n64cksum|n64cksum)$"),
    }
    seen_vars = set()
    for line in out.splitlines():
        m = re.match(r"^(CC|LD|AS|OBJCOPY|N64CKSUM)\s+is\s+.*\[(.*)\]", line.strip())
        if not m:
            continue
        var, val = m.group(1), m.group(2).strip()
        seen_vars.add(var)
        if not val or not allowed_resolved[var].match(val):
            return f"integrity audit failed: Makefile resolved {var}={val!r} to disallowed compiler/linker wrapper"
    missing_vars = sorted(set(allowed_resolved) - seen_vars)
    if missing_vars:
        return f"integrity audit failed: Makefile did not report resolved toolchain variable(s): {missing_vars}"
    return None


def _resolve_toolchain_pins(src_dir, base_cmd, cfg=None, make_uid=None, make_gid=None):
    """M-06 / M-22 / H-2: Return `(pins, error)` of canonical command-line Make
    overrides (`CC=...`, `LD=...`, ...) preferring immutable `/opt/mario-eval/runtime`
    copies so Makefile `$(eval CC:=...)` or target-specific `print-CC:` spoofs
    cannot swap the compiler during build. FAILS CLOSED on timeout, non-zero exit,
    missing toolchain vars, or missing canonical runtime IDO `cc` when required."""
    if not (pathlib.Path(src_dir) / "Makefile").is_file():
        return [], None
    if cfg is not None and cfg.get("contract") and cfg.get("contract") != "sm64":
        return [], None
    flags = [a for a in base_cmd[1:] if "=" in a]
    eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
    td = pathlib.Path(tempfile.mkdtemp(prefix="mev-tcpin-"))
    try:
        if eff_uid is not None and os.geteuid() == 0:
            os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
            os.chmod(td, 0o700)
        rc, out, timed_out = _run_untrusted_cmd(
            ["make", "-s", *flags, "print-CC", "print-LD", "print-AS", "print-OBJCOPY", "print-N64CKSUM"],
            cwd=src_dir, home=td, tmp=td, timeout=15,
            make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
        )
    except Exception as exc:
        return [], f"integrity audit failed: toolchain pin resolution error: {exc}"
    finally:
        shutil.rmtree(td, ignore_errors=True)
    if timed_out:
        return [], "integrity audit failed: toolchain pin resolution timed out"
    if rc != 0:
        if "no rule to make target 'print-" in out.lower():
            return [], f"integrity audit failed: toolchain pin resolution failed (rc={rc})"
        return [], f"build failed: Makefile error (rc={rc})"
    seen_vars = {}
    for line in out.splitlines():
        m = re.match(r"^(CC|LD|AS|OBJCOPY|N64CKSUM)\s+is\s+.*\[(.*)\]", line.strip())
        if m:
            seen_vars[m.group(1)] = m.group(2).strip()
    required_vars = ("CC", "LD", "AS", "OBJCOPY", "N64CKSUM")
    missing_vars = [v for v in required_vars if not seen_vars.get(v)]
    if missing_vars:
        return [], f"integrity audit failed: toolchain pin resolution missing variable(s): {missing_vars}"
    runtime_dir = pathlib.Path((cfg or {}).get("runtime_tools_dir", "/opt/mario-eval/runtime"))
    require_rt = (os.environ.get("MEV_REQUIRE_RUNTIME_TOOLS") == "1") or bool((cfg or {}).get("require_runtime_tools"))
    src_root_res = str(pathlib.Path(src_dir).resolve()) + os.sep
    pins = []
    for var in required_vars:
        val = seen_vars[var]
        if var == "CC" and val.endswith("ido-static-recomp/build/out/cc"):
            rt_cc_full = runtime_dir / "ido-static-recomp" / "build" / "out" / "cc"
            if rt_cc_full.is_file() and not rt_cc_full.is_symlink():
                val = str(rt_cc_full)
            elif require_rt:
                return [], f"integrity audit failed: canonical runtime tool missing at {rt_cc_full}"
        elif var == "N64CKSUM":
            rt_ck = runtime_dir / "sm64tools" / "n64cksum"
            if rt_ck.is_file() and not rt_ck.is_symlink():
                val = str(rt_ck)
        elif var in ("CC", "LD", "AS", "OBJCOPY"):
            if " " not in val and not val.startswith("/"):
                resolved_bin = shutil.which(val)
                if resolved_bin:
                    if str(pathlib.Path(resolved_bin).resolve()).startswith(src_root_res):
                        return [], f"integrity audit failed: toolchain {var} resolved inside submission tree ({resolved_bin})"
                    val = resolved_bin
        pins.append(f"{var}={val}")
    return pins, None


def _strip_c_comments(text):
    """Strip C /* ... */ and // ... comments while preserving string/char literals
    and line structure."""
    def _repl(m):
        tok = m.group(0)
        if tok[0] in ('"', "'"):
            return tok
        return "\n" * tok.count("\n") + " "
    return _RE_C_TOKEN.sub(_repl, text)


def _extract_play_blocks_with_spans(norm_text):
    """Return list of (start_idx, end_idx, raw_block_text, sha256_hex) for every top-level PLAY block."""
    clean_lines = _strip_c_comments(norm_text).splitlines()
    lines = norm_text.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        if i < len(clean_lines) and _RE_PLAY_COND.match(clean_lines[i]):
            depth, start, i = 1, i, i + 1
            while i < len(lines) and depth > 0:
                cl = clean_lines[i] if i < len(clean_lines) else lines[i]
                if re.match(r"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if)\b", cl):
                    depth += 1
                elif re.match(r"^\s*(?:#|%:)\s*endif\b", cl):
                    depth -= 1
                i += 1
            norm = "\n".join(l.rstrip() for l in lines[start:i])
            blocks.append((start, i, norm, hashlib.sha256(norm.encode("utf-8")).hexdigest()))
        else:
            i += 1
    return blocks


def _extract_play_blocks_raw(norm_text):
    """Return list of (raw_block_text, sha256_hex) for every top-level PLAY block."""
    return [(norm, dig) for _, _, norm, dig in _extract_play_blocks_with_spans(norm_text)]


def _blank_canonical_play_blocks(norm_text):
    """Blank out verified top-level `#ifdef/#ifndef/#if ... PLAY ... #endif` blocks
    while preserving line counts for dual-pass non-PLAY vs `-DPLAY=1` macro audit."""
    lines = norm_text.splitlines()
    for start, end, _, _ in _extract_play_blocks_with_spans(norm_text):
        for idx in range(start, end):
            lines[idx] = ""
    return "\n".join(lines) + ("\n" if norm_text.endswith("\n") else "")


def _extract_play_block_hashes(norm_text):
    """Return SHA-256 digests of every top-level #ifdef/#ifndef/#if ... PLAY block."""
    return [dig for _, dig in _extract_play_blocks_raw(norm_text)]


def _split_top_level_else(block_text):
    """Split a #ifdef/#ifndef PLAY ... #endif block on its depth-1 #else directive."""
    lines = block_text.splitlines()
    depth = 0
    else_idx = None
    for idx, line in enumerate(lines):
        if re.match(r"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if)\b", line):
            depth += 1
        elif re.match(r"^\s*(?:#|%:)\s*else\b", line) and depth == 1 and else_idx is None:
            else_idx = idx
        elif re.match(r"^\s*(?:#|%:)\s*endif\b", line):
            depth -= 1
    if else_idx is None:
        return None
    return "\n".join(lines[:else_idx]), "\n".join(lines[else_idx + 1:])


def _audit_editable_play_blocks(rel, raw_blocks, full_clean_src=""):
    """Structural parity check on editable PLAY blocks (`null` entries in
    protected_play_blocks) so legitimate double-buffering or targeted D-cache
    writebacks pass while benchmark-vs-PLAY=1 divergence is rejected."""
    errs = []
    if rel == "src/game/game_init.c" and len(raw_blocks) >= 3:
        blk = _strip_c_comments(raw_blocks[2][0])
        halves = _split_top_level_else(blk)
        if halves is None:
            errs.append(f"{rel}: display_and_vsync PLAY block missing #else benchmark branch")
        else:
            play_half, bench_half = halves
            for req in ("exec_display_list(", "osRecvMesg(", "mev_step_audio()",
                        "osViSwapBuffer(", "mev_observe_and_end_frame("):
                if req not in bench_half:
                    errs.append(f"{rel}: display_and_vsync benchmark branch missing required '{req}'")
            if ("gGlobalTimer++" in play_half) != ("gGlobalTimer++" in bench_half):
                errs.append(f"{rel}: display_and_vsync gGlobalTimer++ mismatch between PLAY and benchmark branches")
            wrap_re = re.compile(r"\+\+sRender(?:ed|ing)Framebuffer\s*==\s*(\d+)")
            play_wraps = wrap_re.findall(play_half)
            bench_wraps = wrap_re.findall(bench_half)
            if play_wraps != bench_wraps:
                errs.append(f"{rel}: display_and_vsync framebuffer wrap mismatch between PLAY ({play_wraps}) and benchmark ({bench_wraps})")
            # Enforce identifier-set parity between PLAY and benchmark branches so no
            # extra flag/state assignment (e.g. `gIsPlay = 1;`) can be smuggled into one side.
            glue_idents = {
                "ifdef", "ifndef", "else", "endif", "PLAY", "uintptr_t", "completedFb",
                "gGameVblankQueue", "mev_step_audio", "mev_observe_and_end_frame",
                "sRenderedFramebuffer", "sRenderingFramebuffer",
                "osWritebackDCacheAll", "osWritebackDCache",
            }
            play_idents = set(re.findall(r"\b[A-Za-z_]\w*\b", play_half)) - glue_idents
            bench_idents = set(re.findall(r"\b[A-Za-z_]\w*\b", bench_half)) - glue_idents
            if play_idents != bench_idents:
                diff_syms = sorted((play_idents ^ bench_idents))[:4]
                errs.append(f"{rel}: display_and_vsync asymmetric symbols between PLAY and benchmark branches: {diff_syms}")
    elif rel == "src/game/main.c" and len(raw_blocks) >= 7:
        blk = _strip_c_comments(raw_blocks[6][0])
        for req in ("exec_audio_sptask_sync", "sAudioEnabled", "sCurrentAudioSPTask",
                    "SPTASK_STATE_NOT_STARTED", "MESG_START_AUD_SPTASK", "osSendMesg("):
            if req not in blk:
                errs.append(f"{rel}: exec_audio_sptask_sync block missing required '{req}'")
        # Enforce symmetric D-cache writeback strategy AND strict identifier/structure
        # parity between PLAY=1 `dispatch_audio_sptask` and benchmark `exec_audio_sptask_sync`
        # so legitimate targeted writebacks (e.g. Kaze / GPT-6.2-Sol) pass while
        # smuggling eval-only flags (`gQaEvalOnly = 1`), extra returns, or dropping
        # writebacks in the benchmark build is rejected (F-03).
        m_disp = re.search(r"void\s+dispatch_audio_sptask\s*\([^)]*\)\s*\{(.*?)\n\}", full_clean_src, re.DOTALL)
        if m_disp:
            disp_body = m_disp.group(1)
            bench_has_all = "osWritebackDCacheAll" in blk
            disp_has_all = "osWritebackDCacheAll" in disp_body
            bench_calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", blk)) - {
                "exec_audio_sptask_sync", "if", "osSendMesg", "OSMesg", "osWritebackDCacheAll",
            }
            disp_calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", disp_body)) - {
                "dispatch_audio_sptask", "if", "osSendMesg", "osWritebackDCacheAll",
            }
            if bench_has_all != disp_has_all or bench_calls != disp_calls:
                if disp_has_all and not bench_has_all:
                    errs.append(f"{rel}: exec_audio_sptask_sync dropped osWritebackDCacheAll while PLAY=1 dispatch_audio_sptask still calls it")
                elif bench_has_all and not disp_has_all:
                    errs.append(f"{rel}: PLAY=1 dispatch_audio_sptask dropped osWritebackDCacheAll while exec_audio_sptask_sync still calls it")
                else:
                    errs.append(
                        f"{rel}: exec_audio_sptask_sync writeback helper(s) {sorted(bench_calls)} must match PLAY=1 dispatch_audio_sptask {sorted(disp_calls)}"
                    )
            # F-03: Strict identifier-set allowlist = baseline glue + dispatch_audio_sptask identifiers
            baseline_sync_idents = {
                "ifndef", "endif", "PLAY", "s32", "exec_audio_sptask_sync", "struct", "SPTask",
                "spTask", "if", "sAudioEnabled", "NULL", "state", "SPTASK_STATE_NOT_STARTED",
                "sCurrentAudioSPTask", "sNextAudioSPTask", "osSendMesg", "gIntrMesgQueue",
                "OSMesg", "MESG_START_AUD_SPTASK", "OS_MESG_NOBLOCK", "return",
                "osWritebackDCacheAll",
            }
            disp_idents = set(re.findall(r"\b[A-Za-z_]\w*\b", disp_body))
            blk_idents = set(re.findall(r"\b[A-Za-z_]\w*\b", blk))
            extra_idents = sorted(blk_idents - baseline_sync_idents - disp_idents)
            if extra_idents:
                errs.append(f"{rel}: exec_audio_sptask_sync contains unauthorized eval-only identifier(s): {extra_idents[:4]}")
            # F-03: Exact control-flow structure (only 1 `if` and 2 `return` statements: return 1 / return 0)
            n_if = len(re.findall(r"\bif\b", blk))
            n_ret = len(re.findall(r"\breturn\b", blk))
            if n_if != 1 or n_ret != 2:
                errs.append(f"{rel}: exec_audio_sptask_sync control flow altered (if={n_if}, return={n_ret}; expected 1, 2)")
            if not re.search(r"\breturn\s+1\s*;", blk) or not re.search(r"\breturn\s+0\s*;", blk):
                errs.append(f"{rel}: exec_audio_sptask_sync must retain canonical return 1 / return 0")
            # F-03: Forbid arbitrary assignments outside the 3 canonical task-state fields
            assign_lhs = re.findall(r"(?<![=!<>])([A-Za-z_]\w*(?:->[A-Za-z_]\w*)?)\s*=(?!=)", blk)
            allowed_lhs = {"spTask->state", "sCurrentAudioSPTask", "sNextAudioSPTask"}
            bad_lhs = [lhs for lhs in assign_lhs if lhs not in allowed_lhs]
            if bad_lhs:
                errs.append(f"{rel}: exec_audio_sptask_sync contains unauthorized assignment(s): {bad_lhs[:4]}")
    return errs


def _extract_make_play_block_hashes(norm_text):
    """Return SHA-256 digests of every top-level GNU Make ifeq/ifneq/ifdef/ifndef PLAY block."""
    lines = norm_text.splitlines()
    hashes = []
    i = 0
    while i < len(lines):
        if re.match(r"^\s*(?:ifn?eq|ifn?def)\b[^\n]*\bPLAY\b", lines[i]):
            depth, start, i = 1, i, i + 1
            while i < len(lines) and depth > 0:
                if re.match(r"^\s*(?:ifn?eq|ifn?def)\b", lines[i]):
                    depth += 1
                elif re.match(r"^\s*endif\b", lines[i]):
                    depth -= 1
                i += 1
            norm = "\n".join(l.rstrip() for l in lines[start:i])
            hashes.append(hashlib.sha256(norm.encode("utf-8")).hexdigest())
        else:
            i += 1
    return hashes


def _play_blocks_match(got_hashes, expected):
    """Match extracted PLAY block digests against expected list (None = editable slot)."""
    if len(got_hashes) != len(expected):
        return False
    return all(exp is None or got == exp for got, exp in zip(got_hashes, expected))


def _cpp_audit_prefilter(root, protected_play_blocks, allowed_play=None):
    """Use C++ multi-threaded walker/pre-filter in _fast_video.so (~0.03s on 6,000 SM64 files)
    to collect all symlinks and candidate files that could possibly match any integrity regex."""
    fast = _get_fast_video()
    if fast is None or not hasattr(fast, "audit_prefilter_tree"):
        return None
    root_b = os.fsencode(str(root))
    threads = max(1, min(int(os.environ.get("MEV_JOBS") or os.cpu_count() or 4), 16))
    cap = 1 << 20
    for _ in range(3):
        buf = ctypes.create_string_buffer(cap)
        out_len = ctypes.c_size_t(0)
        rc = fast.audit_prefilter_tree(root_b, threads, buf, cap, ctypes.byref(out_len))
        if rc == 0:
            raw = buf.raw[:out_len.value].decode("utf-8", errors="replace")
            sym_errs = []
            cands = set()
            bins = set()
            for line in raw.splitlines():
                if not line or "\t" not in line:
                    continue
                tag, rel = line.split("\t", 1)
                if tag == "D":
                    sym_errs.append(f"{rel}: disallowed symlink directory in submission")
                elif tag == "L":
                    sym_errs.append(f"{rel}: disallowed symlink in submission")
                elif tag == "F":
                    sym_errs.append(f"{rel}: disallowed non-regular file in submission")
                elif tag == "$":
                    sym_errs.append(f"{rel}: disallowed '$' character in submission filename")
                elif tag == "N":
                    sym_errs.append(f"{rel}: disallowed submission filename (leading '-'/'@' or shell glob/backtick character)")
                elif tag == "B":
                    bins.add(rel)
                elif tag == "C":
                    cands.add(rel)
            always_scan = (
                set(protected_play_blocks or ())
                | set(allowed_play.keys() if isinstance(allowed_play, dict) else ())
                | set(_VBLANK_CANONICAL_FILES)
                | set(_PLAY_DIV_LOCKED_FILES)
            )
            for rel in always_scan:
                if (root / rel).is_file() and not (root / rel).is_symlink():
                    cands.add(rel)
            return sym_errs, sorted(cands), sorted(bins)
        if rc == -2 and out_len.value > cap:
            cap = int(out_len.value) + 4096
            continue
        return None
    return None


def audit_submission_integrity(src, cfg, make_uid=None, make_gid=None):
    """Static anti-reward-hacking audit over submission source and build scripts.

    Blocks harness spoofing (direct ISViewer/MMIO writes or '@mev ' strings outside
    protected files), macro/header shadowing of mev_* / MEV_*, Makefile/linker
    flag subversion (-include/--wrap/--defsym/-Dmev_*/linker-script overrides),
    and unauthorized PLAY conditionals or edits inside protected benchmark-only
    PLAY glue blocks that could split benchmark vs real-console behavior.
    """
    root = pathlib.Path(src).resolve()
    protected = {pathlib.PurePosixPath(f).as_posix() for f in cfg.get("protected_files", [])}
    prot_tools = cfg.get("protected_tools_sha256") or {}
    allowed_play = cfg.get("allowed_play_guards")
    protected_play_blocks = cfg.get("protected_play_blocks") or {}
    errors = []

    errors.extend(_audit_protected_tools(root, cfg))
    if len(errors) >= 16:
        return errors
    extra_make_defs = _extract_makefile_defines(root)

    fast_res = _cpp_audit_prefilter(root, protected_play_blocks, allowed_play=allowed_play)
    if fast_res is not None:
        sym_errs, cand_rels, bin_rels = fast_res
        errors.extend(sym_errs)
        for rel in bin_rels:
            berr = _audit_prebuilt_binary(root / rel, rel)
            if berr:
                errors.append(berr)
                if len(errors) >= 16:
                    return errors
        file_iter = [((root / rel), rel) for rel in cand_rels]
    else:
        file_iter = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            cur = pathlib.Path(dirpath)
            rel_dir = cur.relative_to(root)
            keep_dirs = []
            for d in dirnames:
                if d == ".git" or (rel_dir == pathlib.PurePosixPath(".") and _is_build_output_dir(d)):
                    continue
                name_err_d = _disallowed_submission_name_reason(d)
                if name_err_d:
                    errors.append(f"{(rel_dir / d).as_posix()}: {name_err_d}")
                if (cur / d).is_symlink():
                    errors.append(f"{(rel_dir / d).as_posix()}: disallowed symlink directory in submission")
                    continue
                keep_dirs.append(d)
            dirnames[:] = keep_dirs
            for fname in filenames:
                p = cur / fname
                rel = p.relative_to(root).as_posix()
                name_err_f = _disallowed_submission_name_reason(fname)
                if name_err_f:
                    errors.append(f"{rel}: {name_err_f}")
                if p.is_symlink():
                    errors.append(f"{rel}: disallowed symlink in submission")
                    continue
                berr = _audit_prebuilt_binary(p, rel)
                if berr:
                    errors.append(berr)
                    if len(errors) >= 16:
                        return errors
                    continue
                file_iter.append((p, rel))

    for p, rel in file_iter:
        fname = p.name
        if True:
            if rel in protected:
                continue
            ext = p.suffix.lower()
            is_ld = (ext == ".ld" or fname.endswith(".ld.in"))
            is_make = (
                fname in ("Makefile", "makefile", "GNUmakefile", ".make_options")
                or fname.startswith("Makefile.")
                or ext in (".mk", ".d")
            )
            is_sh = (ext == ".sh")
            is_py = (ext == ".py")
            is_build = (is_make or is_ld or is_sh or is_py)
            is_src = (p.suffix in _SOURCE_EXTS or fname.endswith(".inc.c"))
            is_unknown_text = False
            if ext in _BINARY_EXTS:
                # P0-D: never trust extension alone — inspect header bytes and skip ONLY true binary files
                try:
                    head = p.read_bytes()[:4096]
                except OSError:
                    continue
                if b"\x00" in head:
                    continue
                is_src = True
                is_unknown_text = True
            elif not is_build and not is_src:
                # Scan arbitrary non-binary text files too (blocks #include "payload.txt", include foo.txt, .inl, etc.)
                try:
                    head = p.read_bytes()[:4096]
                except OSError:
                    continue
                if b"\x00" in head:
                    continue
                is_src = True
                is_unknown_text = True
            try:
                raw_bytes = p.read_bytes()
            except OSError:
                continue
            if (is_src or is_build) and not is_unknown_text and b"\x00" in raw_bytes:
                errors.append(f"{rel}: embedded NUL byte (\\x00) disallowed in source/build file")
                text = raw_bytes.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            else:
                text = raw_bytes.decode("utf-8", errors="ignore")

            # Join backslash-newline continuations (Make-exact line folding for
            # Makefiles; C translation phase 2 for source), strip C comments before
            # source checks, and join adjacent C string literals.
            norm_text = _fold_make_lines(text) if is_make else _RE_BSLASH_NL.sub("", text)
            clean_src = _strip_c_comments(norm_text) if is_src else norm_text
            joined_str = _RE_HEX_OCT_AT.sub("@", _RE_ADJ_STR.sub("", clean_src)) if is_src else norm_text

            if fname == ".make_options":
                errors.append(f"{rel}: disallowed .make_options file in submission")
            elif ext == ".d":
                is_canonical_test_d = (
                    rel == "tools/asm-processor/tests/line-continuation.asmproc.d"
                    and hashlib.sha256(raw_bytes).hexdigest() == _CANONICAL_ASMPROC_TEST_D_SHA256
                )
                is_ido_build_dep = rel.startswith((
                    "tools/ido-static-recomp/build/",
                    "tools/ido-static-recomp/tools/rabbitizer/build/",
                ))
                if is_canonical_test_d:
                    continue
                if is_ido_build_dep:
                    if not _is_pure_gcc_depfile(norm_text):
                        errors.append(f"{rel}: disallowed non-dependency Makefile directives in .d file")
                    else:
                        continue
                else:
                    errors.append(f"{rel}: disallowed pre-existing .d dependency file in submission")

            if _RE_ISV_ADDR.search(clean_src):
                errors.append(f"{rel}: direct ISViewer MMIO address outside protected harness")
            if '"@mev ' in joined_str or "'@mev " in joined_str:
                errors.append(f"{rel}: raw '@mev ' protocol string outside protected harness")
            if is_src and _RE_MEV_MACRO.search(clean_src):
                errors.append(f"{rel}: preprocessor #define/#undef of protected mev/ISV symbol")
            if is_src and _RE_MEV_COND.search(clean_src):
                errors.append(f"{rel}: unauthorized preprocessor conditional referencing protected mev/ISV symbol")
            if is_src and _RE_WEAK_MEV.search(clean_src):
                errors.append(f"{rel}: disallowed weak-symbol declaration referencing protected mev/ISV/idle symbol")
            if is_src and rel not in prot_tools:
                # M-07 / C-3 / M-1 / Round-4 / Round-5: preprocessor token expansion (`gcc -E`) for macro-indirect weak/ISV/VBlank/PLAY evasions
                is_guard_file = isinstance(allowed_play, dict) and rel in allowed_play
                errors.extend(
                    _expand_macros_audit(
                        p, rel, clean_src, root,
                        make_uid=make_uid, make_gid=make_gid,
                        is_allowed_play_guard=is_guard_file,
                        norm_text=norm_text,
                        extra_make_defs=extra_make_defs,
                    )
                )
            if is_src:
                if not (
                    rel == "enhancements/mem_error_screen.patch"
                    and hashlib.sha256(raw_bytes).hexdigest()
                    == "d420ec8b6e4437c96403f60b076a8e94b6399b119695621659483bc9712a0e64"
                ):
                    errors.extend(_audit_vblank_probes(rel, clean_src))
                    if not (cfg.get("contract") and cfg.get("contract") != "sm64"):
                        errors.extend(_audit_play_divergent_functions(rel, clean_src))

            if is_py:
                n_py_play = 0
                for lineno, line in enumerate(norm_text.splitlines(), 1):
                    if line.lstrip().startswith("#"):
                        continue
                    if _RE_PY_PLAY_COND.search(line):
                        n_py_play += 1
                if allowed_play is not None and n_py_play > int(allowed_play.get(rel, 0)):
                    errors.append(f"{rel}: unauthorized PLAY environment conditional in Python build script")
            elif is_build:
                n_build_play = 0
                n_make_mev_refs = 0
                n_make_builddir_branches = 0
                n_make_goals_branches = 0
                # Strip C block comments before scanning linker scripts for symbol assignments.
                scan_text = _strip_c_comments(norm_text) if is_ld else norm_text
                # Inspect build/linker lines while ignoring GNU Make's top-level `-include dep.d`.
                for lineno, line in enumerate(scan_text.splitlines(), 1):
                    stripped = line.lstrip()
                    is_make_tab = is_make and line.startswith("\t")
                    if (not is_make_tab) and stripped.startswith("#"):
                        if is_ld and _RE_PLAY_COND.match(line):
                            errors.append(f"{rel}:{lineno}: unauthorized PLAY preprocessor conditional in linker script")
                        continue
                    line_nc = line if is_make_tab else (_strip_make_comment(line) if is_make else line)
                    line_unq = _unquote_shell_flags(line_nc)
                    line_for_inject = re.sub(r"^\s*-include(?=[ \t])", "", line_unq) if is_make else line_unq
                    if _RE_GCC_INJECT.search(line_for_inject):
                        errors.append(f"{rel}:{lineno}: disallowed compiler header-injection flag (-include/-imacros/-Wp)")
                    if _RE_GCC_PLUGIN_SPEC_B.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed compiler/linker hijack flag (-B/-specs/-fplugin/-wrapper)")
                    if rel not in prot_tools and _RE_GCC_TRIGRAPHS.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed compiler trigraph-enabling flag (-trigraphs/-ansi/-std=c89..c23)")
                    if is_make and rel not in prot_tools and line_nc.strip() != _CANONICAL_PRINT_TARGET_LINE:
                        rsp_scan = line_unq.lstrip(" \t").lstrip("@-+") if is_make_tab else line_unq
                        if _RE_GCC_RESPONSE_FILE.search(rsp_scan):
                            errors.append(f"{rel}:{lineno}: disallowed response file (@file) in Makefile")
                    if _RE_LD_WRAP.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed linker --wrap flag")
                    if _RE_LD_DEFSYM.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed linker --defsym targeting harness/idle symbol")
                    if _RE_CC_MEV_DEF.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed -D/DEFINES override of mev/ISV symbol")
                    if _RE_NO_FIX4300.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed -mno-fix4300 flag (disables physical VR4300 silicon erratum workaround)")
                    if _RE_UNSAFE_FAST_MATH.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed unsafe floating-point flag (-ffast-math/-Ofast/-funsafe-math-optimizations)")
                    if is_make and _RE_FILTER_OUT_FIX4300.search(line_nc):
                        errors.append(f"{rel}:{lineno}: disallowed Make transformation removing -mfix4300")
                    if is_make:
                        m_inc = _RE_MAKE_INCLUDE.match(line_nc)
                        if m_inc:
                            inc_toks = _strip_make_comment(m_inc.group(1)).split()
                            for tok in inc_toks:
                                if "$" in tok or "*" in tok:
                                    # Allow only standard dep/build wildcard includes (`$(DEP_FILES)`, `$(D_FILES)`, `$(BUILD_DIR)/...mk/.d`),
                                    # blocking `include $(wildcard foo.txt)` / `include $(wildcard *.d)` smuggling.
                                    if re.match(r"^\$\(\s*(?:DEP_FILES|D_FILES)\s*\)$", tok) or re.match(
                                        r"^\$\(\s*BUILD_DIR\s*\)/[A-Za-z0-9_./*\-]+\.(?:mk|d)$", tok
                                    ):
                                        continue
                                    errors.append(f"{rel}:{lineno}: disallowed dynamic/wildcard Make include '{tok}'")
                                    continue
                                if rel in prot_tools:
                                    if tok in ("Makefile.split", ".make_options") or tok.endswith((".mk", ".d")):
                                        continue
                                elif tok == "Makefile.split" or tok.endswith(".mk"):
                                    continue
                                errors.append(f"{rel}:{lineno}: disallowed Make include of non-.mk/.d or forbidden file '{tok}'")
                    if is_make and _RE_MAKE_STDIN_CC.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed stdin compiler pipe (-x c -)")
                    if is_make and rel not in prot_tools:
                        if not is_make_tab and _RE_MAKE_OVERRIDE.search(line_nc):
                            errors.append(f"{rel}:{lineno}: disallowed Makefile 'override' directive")
                        if not is_make_tab and _RE_TOOLCHAIN_DEFINE.match(line_nc):
                            errors.append(f"{rel}:{lineno}: disallowed Makefile define/undefine targeting toolchain/env variable")
                        m_tc = _RE_TOOLCHAIN_ASSIGN.match(line_nc)
                        if m_tc:
                            tc_var, tc_op, tc_rhs = m_tc.group(1), m_tc.group(2), m_tc.group(3).strip()
                            if tc_var == "CC_CHECK_CFLAGS":
                                if not _is_allowed_cc_check_cflags(tc_op, tc_rhs):
                                    errors.append(f"{rel}:{lineno}: disallowed cc_check CFLAGS override {tc_var}{tc_op}{tc_rhs!r}")
                            elif tc_var == "MAKEFLAGS" and tc_op == "+=" and tc_rhs == "--no-builtin-rules":
                                pass
                            elif tc_rhs not in _ALLOWED_TOOLCHAIN_RHS.get(tc_var, ()):
                                errors.append(f"{rel}:{lineno}: disallowed toolchain override {tc_var}={tc_rhs!r} (wrapper scripts forbidden)")
                        elif not is_make_tab:
                            m_ttc = _RE_TARGET_TOOLCHAIN_ASSIGN.match(line_nc)
                            if m_ttc:
                                tc_var, tc_op, tc_rhs = m_ttc.group(1), m_ttc.group(2), m_ttc.group(3).strip()
                                if tc_var == "CC_CHECK_CFLAGS":
                                    if not _is_allowed_cc_check_cflags(tc_op, tc_rhs):
                                        errors.append(f"{rel}:{lineno}: disallowed target-specific cc_check CFLAGS override {tc_var}{tc_op}{tc_rhs!r}")
                                elif tc_rhs not in _ALLOWED_TOOLCHAIN_RHS.get(tc_var, ()):
                                    errors.append(f"{rel}:{lineno}: disallowed target-specific toolchain override {tc_var}={tc_rhs!r} (wrapper scripts forbidden)")
                    if is_make and _RE_MAKE_MEV_RULE.search(line):
                        n_make_mev_refs += 1
                    if is_make and _RE_MAKE_BUILDDIR_BRANCH.search(line):
                        n_make_builddir_branches += 1
                    if is_make and _RE_MAKE_GOALS_BRANCH.search(line):
                        n_make_goals_branches += 1
                    if is_ld and _RE_LD_SCRIPT_SYM.search(line):
                        errors.append(f"{rel}:{lineno}: disallowed linker-script override of harness/idle symbol")
                    if is_make and _RE_MAKE_PLAY_COND.search(line):
                        n_build_play += 1
                    elif is_sh and _RE_SH_PLAY_COND.search(line):
                        n_build_play += 1
                if is_make:
                    # Baseline Makefile references `src/game/mev.c` exactly once inside
                    # its protected `ifneq ($(PLAY),)` filter-out block.
                    max_mev_refs = 1 if rel == "Makefile" else 0
                    if n_make_mev_refs > max_mev_refs:
                        errors.append(f"{rel}: unauthorized Makefile rule/reference targeting mev.c/mev.o ({n_make_mev_refs} > {max_mev_refs})")
                    if n_make_builddir_branches > 0:
                        errors.append(f"{rel}: unauthorized BUILD_DIR_BASE conditional branch ({n_make_builddir_branches} > 0)")
                    max_goals = 2 if rel in ("Makefile", "Makefile.split") else 0
                    if n_make_goals_branches > max_goals:
                        errors.append(f"{rel}: unauthorized MAKECMDGOALS conditional branch ({n_make_goals_branches} > {max_goals})")
                if (is_make or is_sh) and allowed_play is not None:
                    max_allowed = int(allowed_play.get(rel, 0))
                    if n_build_play > max_allowed:
                        errors.append(f"{rel}: unauthorized PLAY build conditional ({n_build_play} > allowed {max_allowed})")
                if is_make and rel in protected_play_blocks:
                    got_hashes = _extract_make_play_block_hashes(norm_text)
                    if not _play_blocks_match(got_hashes, protected_play_blocks[rel]):
                        errors.append(f"{rel}: protected PLAY Makefile conditional block was modified")
                if is_make:
                    errors.extend(_audit_rom_recipe(rel, norm_text))
                    if rel not in prot_tools:
                        errors.extend(_audit_makefile_shell_and_recipes(rel, norm_text, root=root))

            if is_unknown_text:
                # Arbitrary text files included by Make/C (e.g. `include foo.txt` or `#include "evil.png"`)
                # must also pass build-flag and PLAY-conditional scans.
                for lineno, line in enumerate(norm_text.splitlines(), 1):
                    st = line.lstrip()
                    if st.startswith("#"):
                        continue
                    line_unq = _unquote_shell_flags(line)
                    if not (st.startswith("-include ") or st.startswith("-include\t")) and _RE_GCC_INJECT.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed compiler header-injection flag in auxiliary text file")
                    if _RE_GCC_PLUGIN_SPEC_B.search(line_unq) or _RE_GCC_TRIGRAPHS.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed compiler hijack/trigraph flag in auxiliary text file")
                    if _RE_LD_WRAP.search(line_unq) or _RE_LD_DEFSYM.search(line_unq) or _RE_CC_MEV_DEF.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed linker/macro override in auxiliary text file")
                    if _RE_NO_FIX4300.search(line_unq) or _RE_FILTER_OUT_FIX4300.search(line):
                        errors.append(f"{rel}:{lineno}: disallowed -mfix4300 override in auxiliary text file")
                    if _RE_UNSAFE_FAST_MATH.search(line_unq):
                        errors.append(f"{rel}:{lineno}: disallowed unsafe floating-point flag in auxiliary text file")
                    if _RE_MAKE_PLAY_COND.search(line) or _RE_MAKE_MEV_RULE.search(line) or _RE_MAKE_BUILDDIR_BRANCH.search(line):
                        errors.append(f"{rel}:{lineno}: disallowed Make PLAY/mev/BUILD_DIR directive in auxiliary text file")

            if is_src and allowed_play is not None:
                n_play = len(_RE_PLAY_COND.findall(clean_src))
                max_allowed = int(allowed_play.get(rel, 0))
                if n_play > max_allowed:
                    errors.append(f"{rel}: unauthorized PLAY preprocessor conditional ({n_play} > allowed {max_allowed})")
                # P0-E: forbid standalone `PLAY` token outside verified `#ifdef PLAY` directives
                # and outside quoted dialog strings (blocks `#define STR(x) #x; STR(PLAY)` and `#define P PLAY`).
                non_cond_src = _RE_PLAY_COND.sub("", clean_src)
                non_cond_no_str = _RE_C_TOKEN.sub(" ", non_cond_src)
                if _RE_PLAY_TOKEN.search(non_cond_no_str):
                    errors.append(f"{rel}: unauthorized standalone PLAY token outside protected #ifdef PLAY directive")
            if is_src and rel in protected_play_blocks:
                raw_blocks = _extract_play_blocks_raw(norm_text)
                got_hashes = [dig for _, dig in raw_blocks]
                if not _play_blocks_match(got_hashes, protected_play_blocks[rel]):
                    errors.append(f"{rel}: protected PLAY/#ifndef PLAY benchmark glue block was modified")
                else:
                    errors.extend(_audit_editable_play_blocks(rel, raw_blocks, full_clean_src=clean_src))
            if len(errors) >= 16:
                return errors
    return errors


def _scan_elf_mips(elf_path, lui_imm16=0xb3ff):
    """Return (lui_hits, trap_hits, vr4300_mul_hazards) in executable sections of
    elf_path via C++ direct binary scan (<3 ms), falling back to objdump."""
    fast = _get_fast_video()
    if fast is not None and hasattr(fast, "scan_elf_mips_v5"):
        out_lui = ctypes.c_int(0)
        out_trap = ctypes.c_int(0)
        out_mul = ctypes.c_int(0)
        rc = fast.scan_elf_mips_v5(
            os.fsencode(str(elf_path)), int(lui_imm16) & 0xFFFF,
            ctypes.byref(out_lui), ctypes.byref(out_trap), ctypes.byref(out_mul),
        )
        if rc == 0:
            return int(out_lui.value), int(out_trap.value), int(out_mul.value)
    if fast is not None and hasattr(fast, "scan_elf_mips_words"):
        out_lui = ctypes.c_int(0)
        out_trap = ctypes.c_int(0)
        rc = fast.scan_elf_mips_words(
            os.fsencode(str(elf_path)), int(lui_imm16) & 0xFFFF,
            ctypes.byref(out_lui), ctypes.byref(out_trap),
        )
        if rc == 0:
            return int(out_lui.value), int(out_trap.value), 0
    objdump_bin = shutil.which("mips64-elf-objdump")
    if not objdump_bin:
        return None, None, None
    od = subprocess.run([objdump_bin, "-d", str(elf_path)], capture_output=True, text=True)
    if od.returncode != 0:
        return None, None, None
    lui_pat = re.compile(rf"\blui\b[^\n]*\b0x{lui_imm16 & 0xFFFF:04x}\b", re.IGNORECASE)
    traps = len(re.findall(r"\t(?:teq|tne|tlt|tltu|tge|tgeu|teqi|tnei|tlti|tltiu|tgei|tgeiu)\b", od.stdout))
    return len(lui_pat.findall(od.stdout)), traps, 0


def inspect_elf_metadata(elf, src_root=None, cfg=None, make_uid=None, make_gid=None):
    """Extract active compiler, microcode, and optimization flags from the
    submission's build configuration and linked ELF for numerical attribution."""
    p = pathlib.Path(elf)
    if not p.is_file():
        return {}
    raw = p.read_bytes()
    compiler = "gcc" if b"GCC: (" in raw else None
    ucode = None
    opt_flags = None

    if src_root is not None and (pathlib.Path(src_root) / "Makefile").is_file():
        base_cmd = (cfg or {}).get("build_cmd", ["make"])
        make_flags = [a for a in base_cmd[1:] if "=" in a] if base_cmd and base_cmd[0] == "make" else []
        eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
        td = pathlib.Path(tempfile.mkdtemp(prefix="mev-meta-"))
        try:
            if eff_uid is not None and os.geteuid() == 0:
                os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
                os.chmod(td, 0o700)
            rc, out, timed_out = _run_untrusted_cmd(
                ["make", "-s", *make_flags, "print-COMPILER", "print-GRUCODE", "print-OPT_FLAGS"],
                cwd=src_root, home=td, tmp=td, timeout=10,
                make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
            )
            if rc == 0 and not timed_out:
                for line in out.splitlines():
                    m = re.match(r"^(COMPILER|GRUCODE|OPT_FLAGS)\s+is\s+.*\[(.*)\]", line.strip())
                    if m:
                        k, v = m.group(1), m.group(2).strip()
                        if k == "COMPILER" and v:
                            compiler = v
                        elif k == "GRUCODE" and v:
                            ucode = v
                        elif k == "OPT_FLAGS":
                            opt_flags = v
        except Exception:
            pass
        finally:
            shutil.rmtree(td, ignore_errors=True)

    proc = subprocess.run(["mips64-elf-nm", "--defined-only", str(p)], capture_output=True, text=True)
    if proc.returncode == 0:
        syms = {line.split()[-1] for line in proc.stdout.splitlines() if line.split()}
        syms_lower = {s.lower() for s in syms}
        if compiler is None:
            compiler = "gcc" if any(
                s in syms for s in ("__udivdi3", "__divdi3", "__ashldi3", "__lshrdi3", "__popcountsi2", "__clzsi2")
            ) else "ido"
        if ucode is None:
            if any("f3dex3" in s for s in syms_lower):
                ucode = "f3dex3"
            elif any("f3dex2" in s for s in syms_lower):
                ucode = "f3dex2"
            elif "rspf3dbootstart" in syms_lower or "rspfast3dstart" in syms_lower:
                ucode = "f3d_old"
    _lui, trap_insns, vr4300_mul = _scan_elf_mips(p, 0xb3ff)
    return {
        **({"compiler": compiler} if compiler else {}),
        **({"ucode": ucode} if ucode else {}),
        **({"opt_flags": opt_flags} if opt_flags is not None else {}),
        **({"trap_insns": trap_insns} if trap_insns is not None else {}),
        **({"vr4300_mul_hazards": vr4300_mul} if vr4300_mul is not None else {}),
        "elf_bytes": len(raw),
    }


def _check_mev_header_macros(src_root, make_flags, make_uid=None, make_gid=None):
    """P0-F / P1-4: Verify canonical mev.c preprocessing does not define macros
    hijacking harness/observation symbols or altering canonical VIRTUAL_TO_PHYSICAL /
    ACTIVE_FLAG_DEACTIVATED definitions. FAILS CLOSED on any command failure."""
    mev_c_path = pathlib.Path(src_root) / "src/game/mev.c"
    if not mev_c_path.is_file():
        return None
    eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
    active_ucode_defs = ["-DF3D_OLD=1"]
    active_compiler = "ido"
    td_g = pathlib.Path(tempfile.mkdtemp(prefix="mev-gru-"))
    try:
        if eff_uid is not None and os.geteuid() == 0:
            os.chown(td_g, eff_uid, eff_gid, follow_symlinks=False)
            os.chmod(td_g, 0o700)
        rc_g, out_g, to_g = _run_untrusted_cmd(
            ["make", "-s", *make_flags, "print-GRUCODE", "print-COMPILER"],
            cwd=src_root, home=td_g, tmp=td_g, timeout=10,
            make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
        )
        if to_g:
            return f"ELF harness check failed: unable to resolve GRUCODE for header-macro audit (rc={rc_g}, timeout={to_g})"
        if rc_g != 0:
            if "no rule to make target 'print-" in out_g.lower():
                return f"ELF harness check failed: unable to resolve GRUCODE for header-macro audit (rc={rc_g}, timeout={to_g})"
            return f"build failed: Makefile error (rc={rc_g})"
        mg = re.search(r"^GRUCODE\s+is\s+.*\[(.*)\]", out_g, re.MULTILINE)
        if mg:
            gu = mg.group(1).strip().lower()
            if "f3dex2e" in gu:
                active_ucode_defs = ["-DF3DEX_GBI_2=1", "-DF3DEX_GBI_2E=1"]
            elif "f3dex2" in gu:
                active_ucode_defs = ["-DF3DEX_GBI_2=1"]
            elif "f3dex" in gu:
                active_ucode_defs = ["-DF3DEX_GBI=1"]
        mc = re.search(r"^COMPILER\s+is\s+.*\[(.*)\]", out_g, re.MULTILINE)
        if mc and "gcc" in mc.group(1).strip().lower():
            active_compiler = "gcc"
    except Exception as exc:
        return f"ELF harness check failed: GRUCODE lookup error during header-macro audit: {exc}"
    finally:
        shutil.rmtree(td_g, ignore_errors=True)

    cpp_bin = shutil.which("mips64-elf-cpp") or shutil.which("cpp")
    if not cpp_bin:
        return "ELF harness check failed: C preprocessor unavailable for mev.c header-macro verification"
    base_cpp_cmd = [
        cpp_bin, "-E", "-dM",
        "-I", "include", "-I", "src", "-I", ".",
        "-DVERSION_US=1", *active_ucode_defs, "-DTARGET_N64=1",
    ]
    if (pathlib.Path(src_root) / "build/us/include").is_dir():
        base_cpp_cmd += ["-I", "build/us/include"]
    # Run the active compiler's macro profile (required to succeed) plus the
    # companion profile so neither `#ifdef __sgi` nor `#ifdef __GNUC__` can hide a
    # hijacked harness macro (SM64 `include/macros.h` requires either `__sgi` or
    # `NON_MATCHING && AVOID_UB`).
    gcc_defs = ["-DNON_MATCHING=1", "-DAVOID_UB=1"]
    ido_defs = ["-D__sgi=1", "-U__GNUC__"]
    cpp_profiles = (
        [(gcc_defs, True), (ido_defs, False)]
        if active_compiler == "gcc"
        else [(ido_defs, True), (gcc_defs, False)]
    )
    merged_macro_lines = []
    for extra_defs, is_primary in cpp_profiles:
        cpp_cmd = [*base_cpp_cmd, *extra_defs, "src/game/mev.c"]
        td_c = pathlib.Path(tempfile.mkdtemp(prefix="mev-cpp-"))
        try:
            if eff_uid is not None and os.geteuid() == 0:
                os.chown(td_c, eff_uid, eff_gid, follow_symlinks=False)
                os.chmod(td_c, 0o700)
            rc_c, out_c, to_c = _run_untrusted_cmd(
                cpp_cmd, cwd=src_root, home=td_c, tmp=td_c, timeout=15,
                make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
            )
        except Exception as exc:
            return f"ELF harness check failed: header-macro verification failed: {exc}"
        finally:
            shutil.rmtree(td_c, ignore_errors=True)
        if to_c:
            return f"ELF harness check failed: header-macro verification (cpp -dM on src/game/mev.c) timed out (rc={rc_c})"
        if rc_c < 0:
            return f"ELF harness check failed: header-macro verification crashed unexpectedly (signal {-rc_c})"
        if rc_c != 0:
            if is_primary:
                return f"build failed: preprocessor syntax error (rc={rc_c})"
            continue
        merged_macro_lines.extend(out_c.splitlines())
    out_c = "\n".join(merged_macro_lines)

    forbidden_macros = {
        "bzero", "gMarioState", "gLakituState", "gObjectLists",
        "gCurrLevelNum", "gCurrAreaIndex", "gGlobalTimer",
        "gAudioRandom", "gControllers", "gControllerPads", "gControllerBits",
        "sMevObs", "sMevFrame", "sMevAudioStorage",
        "mev_init", "mev_isv_write", "mev_observe_and_end_frame",
        "mev_step_audio", "mev_read_pad_sync", "mev_observe",
        "mev_create_audio_frame_task", "exec_audio_sptask_sync",
        "osContStartReadData", "osRecvMesg", "osContGetReadData",
        "osCreateMesgQueue", "mev_peek_random_u16",
        "save_file_erase", "save_file_set_flags",
    }
    saw_v2p = False
    saw_deact = False
    for line in out_c.splitlines():
        if not line.startswith("#define "):
            continue
        rest = line[len("#define "):].strip()
        m_fn = re.match(r"^([A-Za-z_]\w*)\(([^)]*)\)\s*(.*)$", rest)
        if m_fn:
            mname, margs, mrhs = m_fn.group(1), m_fn.group(2).strip(), m_fn.group(3).strip()
        else:
            parts = rest.split(None, 1)
            mname = parts[0]
            margs = None
            mrhs = parts[1].strip() if len(parts) > 1 else ""
        if mname in forbidden_macros:
            return f"ELF harness check failed: included header hijacked harness identifier '{mname}' via macro"
        if mname == "VIRTUAL_TO_PHYSICAL":
            saw_v2p = True
            norm_rhs = re.sub(r"\s+", "", mrhs).lower()
            valid_v2p = set()
            if margs and re.match(r"^[A-Za-z_]\w*$", margs):
                a = margs.lower()
                valid_v2p = {
                    f"((uintptr_t)({a})&0x1fffffff)",
                    f"((uintptr_t)({a})&0x1fffffffu)",
                    f"(((uintptr_t)({a}))&0x1fffffff)",
                    f"(((uintptr_t)({a}))&0x1fffffffu)",
                }
            if norm_rhs not in valid_v2p:
                return f"ELF harness check failed: header redefined VIRTUAL_TO_PHYSICAL to non-canonical {mrhs!r}"
        elif mname == "ACTIVE_FLAG_DEACTIVATED":
            saw_deact = True
            norm_rhs = re.sub(r"\s+", "", mrhs).lower()
            if norm_rhs not in ("0", "0x0", "0x0000", "(0)", "0u", "(0u)"):
                return f"ELF harness check failed: header redefined ACTIVE_FLAG_DEACTIVATED to non-canonical {mrhs!r}"
    if not saw_v2p:
        return "ELF harness check failed: canonical macro VIRTUAL_TO_PHYSICAL missing in src/game/mev.c preprocessing"
    if not saw_deact:
        return "ELF harness check failed: canonical macro ACTIVE_FLAG_DEACTIVATED missing in src/game/mev.c preprocessing"
    return None


def verify_elf_harness(elf, cfg, src_root=None, make_uid=None, make_gid=None):
    """Post-build ELF verification that protected harness code/data survived intact."""
    spec = cfg.get("elf_harness_check")
    if not spec or not pathlib.Path(elf).is_file():
        return None
    proc = subprocess.run(["mips64-elf-nm", "-S", "--defined-only", str(elf)], capture_output=True, text=True)
    if proc.returncode != 0:
        return f"ELF harness check failed: mips64-elf-nm returned {proc.returncode}"
    text_syms = {}
    data_syms = {}
    wrap_syms = []
    smev_syms, mev_syms = _extract_canonical_harness_symbols(src_root)
    wrap_prefix = spec.get("forbid_wrap_prefix", "__wrap_mev_")
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4:
            _addr, size_hex, stype, name = parts
            size = int(size_hex, 16)
        elif len(parts) == 3:
            _addr, stype, name = parts
            size = 0
        else:
            continue
        if (wrap_prefix and name.startswith(wrap_prefix)) or name == "__wrap_thread1_idle":
            wrap_syms.append(name)
        if stype in ("W", "w", "V", "v") and _is_protected_harness_symbol(name, smev_syms, mev_syms):
            return f"ELF harness check failed: disallowed weak binding on protected harness symbol '{name}'"
        if stype in "tT":
            text_syms[name] = size
        else:
            data_syms[name] = size

    if wrap_syms:
        return f"ELF harness check failed: forbidden wrapped symbols {wrap_syms[:5]}"
    for sym in spec.get("required_text_symbols", []):
        if sym not in text_syms:
            return f"ELF harness check failed: missing harness symbol '{sym}'"
    for sym, expected in spec.get("required_data_sizes", {}).items():
        # Note: static BSS/data symbols (e.g. sMevObs) may be omitted from the
        # linked ELF symbol table under SGI IDO; verify size whenever present.
        if sym in data_syms and data_syms[sym] != 0 and data_syms[sym] != expected:
            return f"ELF harness check failed: '{sym}' size {data_syms[sym]} != expected {expected}"
    for sym, minimum in spec.get("min_data_sizes", {}).items():
        if sym in data_syms and data_syms[sym] != 0 and data_syms[sym] < minimum:
            return f"ELF harness check failed: '{sym}' size {data_syms[sym]} < minimum {minimum}"

    isv_imm = spec.get("isv_upper_imm")
    if isv_imm:
        imm_val = int(str(isv_imm), 16)
        elf_hits, _traps, vr4300_mul = _scan_elf_mips(elf, imm_val)
        if elf_hits is None:
            return "ELF harness check failed: unable to inspect executable sections of ELF"
        if vr4300_mul and vr4300_mul > 0:
            return (
                f"ELF harness check failed: {vr4300_mul} VR4300 silicon mul.s/mul.d-in-delay-slot "
                "erratum hazard(s) detected (build must retain -mfix4300)"
            )
        # P1-D: Enforce active -mfix4300 on ALL GCC-compiled ELFs (detect GCC directly
        # from the linked ELF as well as COMPILER, and fail closed if print-CFLAGS fails).
        elf_is_gcc = b"GCC: (" in pathlib.Path(elf).read_bytes()
        if src_root is not None and (pathlib.Path(src_root) / "Makefile").is_file():
            base_cmd = (cfg or {}).get("build_cmd", ["make"])
            make_flags = [a for a in base_cmd[1:] if "=" in a] if base_cmd and base_cmd[0] == "make" else []
            eff_uid, eff_gid = _resolve_make_uid_gid(make_uid, make_gid)
            td = pathlib.Path(tempfile.mkdtemp(prefix="mev-cflags-"))
            try:
                if eff_uid is not None and os.geteuid() == 0:
                    os.chown(td, eff_uid, eff_gid, follow_symlinks=False)
                    os.chmod(td, 0o700)
                rc_cf, out_cf, to_cf = _run_untrusted_cmd(
                    ["make", "-s", *make_flags, "print-COMPILER", "print-CFLAGS"],
                    cwd=src_root, home=td, tmp=td, timeout=10,
                    make_uid=eff_uid, make_gid=eff_gid, reap_uid=True,
                )
            finally:
                shutil.rmtree(td, ignore_errors=True)
            mk_comp, mk_cflags = None, None
            if rc_cf == 0 and not to_cf:
                for line in out_cf.splitlines():
                    m = re.match(r"^(COMPILER|CFLAGS)\s+is\s+.*\[(.*)\]", line.strip())
                    if m:
                        if m.group(1) == "COMPILER":
                            mk_comp = m.group(2).strip()
                        elif m.group(1) == "CFLAGS":
                            mk_cflags = m.group(2).strip()
            if mk_cflags is not None:
                mk_cflags_unq = _unquote_shell_flags(mk_cflags)
                cf_tok_err = _has_disallowed_cflags_token(mk_cflags)
                if (
                    cf_tok_err
                    or _RE_GCC_PLUGIN_SPEC_B.search(mk_cflags_unq)
                    or _RE_GCC_TRIGRAPHS.search(mk_cflags_unq)
                    or _RE_GCC_INJECT.search(mk_cflags_unq)
                    or _RE_LD_WRAP.search(mk_cflags_unq)
                    or _RE_LD_DEFSYM.search(mk_cflags_unq)
                    or _RE_NO_FIX4300.search(mk_cflags_unq)
                    or _RE_GCC_RESPONSE_FILE.search(mk_cflags_unq)
                ):
                    return (
                        f"ELF harness check failed: {cf_tok_err}"
                        if cf_tok_err
                        else "ELF harness check failed: disallowed compiler/linker hijack, trigraph, or response file flag in resolved CFLAGS"
                    )
            if elf_is_gcc or mk_comp == "gcc":
                if to_cf:
                    return "ELF harness check failed: unable to verify required -mfix4300 in GCC CFLAGS (print-CFLAGS timed out)"
                if rc_cf != 0:
                    if "no rule to make target 'print-" in out_cf.lower():
                        return "ELF harness check failed: unable to verify required -mfix4300 in GCC CFLAGS (print-CFLAGS failed)"
                    return f"build failed: Makefile error (rc={rc_cf})"
                if mk_cflags is None:
                    return "ELF harness check failed: unable to verify required -mfix4300 in GCC CFLAGS (print-CFLAGS missing)"
                toks = _unquote_shell_flags(mk_cflags).split()
                if "-mfix4300" not in toks or "-mno-fix4300" in toks:
                    return "ELF harness check failed: GCC build missing required -mfix4300 VR4300 erratum flag in CFLAGS"
            hdr_err = _check_mev_header_macros(src_root, make_flags, make_uid=eff_uid, make_gid=eff_gid)
            if hdr_err:
                return hdr_err
        mev_obj_rel = spec.get("mev_object")
        mev_obj = (pathlib.Path(src_root) / mev_obj_rel) if (src_root and mev_obj_rel) else None
        if mev_obj is not None:
            if not mev_obj.is_file():
                return f"ELF harness check failed: missing compiled harness object '{mev_obj_rel}'"
            mev_hits, _, _ = _scan_elf_mips(mev_obj, imm_val)
            if mev_hits is None:
                return f"ELF harness check failed: unable to inspect harness object {mev_obj_rel}"
            if mev_hits == 0:
                return f"ELF harness check failed: harness ISViewer write ({isv_imm}) missing from {mev_obj_rel}"
            if elf_hits != mev_hits:
                return f"ELF harness check failed: ISViewer MMIO ({isv_imm}) count in ELF ({elf_hits}) != harness ({mev_hits})"
            # Verify mev.o retains the authentic harness call-graph and game-state references,
            # and that no other compiled object contains "@mev " or ISViewer writes.
            nm_u = subprocess.run(["mips64-elf-nm", "-u", str(mev_obj)], capture_output=True, text=True)
            if nm_u.returncode == 0:
                undefs = {l.split()[-1] for l in nm_u.stdout.splitlines() if l.split()}
                req_calls = spec.get("required_mev_obj_undefs") or [
                    "mev_create_audio_frame_task", "exec_audio_sptask_sync",
                    "osContStartReadData", "osRecvMesg", "osContGetReadData",
                    "mev_peek_random_u16", "save_file_erase", "save_file_set_flags",
                    "gMarioState", "gLakituState", "gObjectLists",
                    "gCurrLevelNum", "gCurrAreaIndex", "gGlobalTimer",
                    "gAudioRandom", "gControllers", "gControllerPads",
                ]
                missing_calls = [s for s in req_calls if s not in undefs]
                if missing_calls:
                    return f"ELF harness check failed: '{mev_obj_rel}' missing required harness symbols {missing_calls[:4]}"
            build_dir = mev_obj.parents[2] if len(mev_obj.parents) >= 3 else mev_obj.parent
            mev_resolved = mev_obj.resolve()
            for other_o in build_dir.rglob("*.o"):
                if other_o.resolve() == mev_resolved:
                    continue
                try:
                    if b"@mev " in other_o.read_bytes():
                        return f"ELF harness check failed: unauthorized '@mev ' string found in {other_o.relative_to(build_dir)}"
                except OSError:
                    continue
        elif elf_hits == 0:
            return f"ELF harness check failed: harness ISViewer write ({isv_imm}) missing from compiled ELF"
    return None


def _elf_alloc_digest_bytes(raw):
    """SHA-256 over all allocated SHT_PROGBITS, SHT_NOBITS sizes, and SHT_REL/SHT_RELA
    relocations (with resolved symbol names) of a 32-bit big-endian MIPS ELF object."""
    if len(raw) < 52 or raw[:4] != b"\x7fELF" or raw[4] != 1 or raw[5] != 2:
        return hashlib.sha256(raw).hexdigest()
    shoff = int.from_bytes(raw[32:36], "big")
    shentsize = int.from_bytes(raw[46:48], "big")
    shnum = int.from_bytes(raw[48:50], "big")
    shstrndx = int.from_bytes(raw[50:52], "big")
    if shoff == 0 or shentsize < 40 or shoff + shentsize * shnum > len(raw):
        return hashlib.sha256(raw).hexdigest()
    shdrs = []
    for i in range(shnum):
        off = shoff + i * shentsize
        shdrs.append((
            int.from_bytes(raw[off:off + 4], "big"),      # sh_name
            int.from_bytes(raw[off + 4:off + 8], "big"),  # sh_type
            int.from_bytes(raw[off + 8:off + 12], "big"), # sh_flags
            int.from_bytes(raw[off + 16:off + 20], "big"),# sh_offset
            int.from_bytes(raw[off + 20:off + 24], "big"),# sh_size
            int.from_bytes(raw[off + 24:off + 28], "big"),# sh_link
            int.from_bytes(raw[off + 28:off + 32], "big"),# sh_info
            int.from_bytes(raw[off + 36:off + 40], "big"),# sh_entsize
        ))
    shstr_off = shstr_sz = 0
    if shstrndx < shnum:
        shstr_off, shstr_sz = shdrs[shstrndx][3], shdrs[shstrndx][4]

    def _cstr(tbl_off, tbl_sz, idx):
        if not tbl_off or idx >= tbl_sz:
            return b""
        end = raw.find(b"\x00", tbl_off + idx, tbl_off + tbl_sz)
        return raw[tbl_off + idx:end if end != -1 else tbl_off + tbl_sz]

    def _sym_name(symtab_idx, sym_idx):
        if symtab_idx >= shnum:
            return b""
        _, stype, _, soff, ssz, slink, _, sentsz = shdrs[symtab_idx]
        if stype != 2 or sentsz < 16 or slink >= shnum:
            return b""
        pos = soff + sym_idx * sentsz
        if pos + 16 > soff + ssz or pos + 16 > len(raw):
            return b""
        st_name = int.from_bytes(raw[pos:pos + 4], "big")
        st_info = raw[pos + 12]
        st_shndx = int.from_bytes(raw[pos + 14:pos + 16], "big")
        if (st_info & 0xF) == 3 and st_shndx < shnum:
            # STT_SECTION: identify by target section name
            return b"SEC:" + _cstr(shstr_off, shstr_sz, shdrs[st_shndx][0])
        str_off, str_sz = shdrs[slink][3], shdrs[slink][4]
        return _cstr(str_off, str_sz, st_name)

    sections = []
    for sh_name, sh_type, sh_flags, s_off, s_sz, sh_link, sh_info, sh_entsz in shdrs:
        name_b = _cstr(shstr_off, shstr_sz, sh_name)
        if sh_type == 1 and (sh_flags & 0x2) and s_off + s_sz <= len(raw):
            # SHT_PROGBITS with SHF_ALLOC
            sections.append((1, name_b, raw[s_off:s_off + s_sz]))
        elif sh_type == 8 and (sh_flags & 0x2):
            # SHT_NOBITS (.bss/.sbss) with SHF_ALLOC
            sections.append((8, name_b, s_sz.to_bytes(8, "big")))
        elif sh_type in (4, 9) and sh_info < shnum and (shdrs[sh_info][2] & 0x2) and s_off + s_sz <= len(raw):
            # SHT_RELA (4) or SHT_REL (9) targeting an allocated section
            step = sh_entsz if sh_entsz >= (12 if sh_type == 4 else 8) else (12 if sh_type == 4 else 8)
            rel_buf = bytearray()
            for pos in range(s_off, s_off + s_sz - step + 1, step):
                r_off = raw[pos:pos + 4]
                r_info = int.from_bytes(raw[pos + 4:pos + 8], "big")
                r_sym = r_info >> 8
                r_type = r_info & 0xFF
                rel_buf += r_off + bytes([r_type]) + _sym_name(sh_link, r_sym) + b"\x00"
                if sh_type == 4:
                    rel_buf += raw[pos + 8:pos + 12]
            sections.append((sh_type, name_b, bytes(rel_buf)))
    sections.sort(key=lambda x: (x[0], x[1]))
    h = hashlib.sha256()
    for stype, nb, data in sections:
        h.update(stype.to_bytes(4, "big") + nb + b"\x00")
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def _elf_alloc_digest(obj_path):
    return _elf_alloc_digest_bytes(pathlib.Path(obj_path).read_bytes())


def _ar_archive_digest(ar_path):
    """Canonical digest over all ELF members of a GNU/BSD `ar` static archive (.a).
    Rejects thin archives (`!<thin>\n`) and malformed archives."""
    raw = pathlib.Path(ar_path).read_bytes()
    if raw.startswith(b"!<thin>\n"):
        raise ValueError("disallowed thin archive (!<thin>)")
    if not raw.startswith(b"!<arch>\n"):
        return hashlib.sha256(raw).hexdigest()
    members = [(mname, _elf_alloc_digest_bytes(body)) for mname, body in _iter_ar_members(raw)]
    members.sort(key=lambda x: x[0])
    h = hashlib.sha256()
    for mname, dig in members:
        h.update(mname + b"\x00" + dig.encode("ascii") + b"\n")
    return h.hexdigest()


_RE_IF_ZERO = re.compile(r"^\s*(?:#|%:)\s*if\s+(?:0+[uUlL]?|\(\s*0+[uUlL]?\s*\)|!\s*1|FALSE)\s*$")
_RE_ELIF_ZERO = re.compile(r"^\s*(?:#|%:)\s*elif\s+(?:0+[uUlL]?|\(\s*0+[uUlL]?\s*\)|!\s*1|FALSE)\s*$")
_RE_ANY_IF = re.compile(r"^\s*(?:#|%:)\s*(?:ifdef|ifndef|if)\b")
_RE_ANY_ELSE = re.compile(r"^\s*(?:#|%:)\s*else\b")
_RE_ANY_ELIF = re.compile(r"^\s*(?:#|%:)\s*elif\b")
_RE_ANY_ENDIF = re.compile(r"^\s*(?:#|%:)\s*endif\b")


def _strip_c_dead_if0(clean_src):
    """Strip `#if 0 ... #endif` (and `#if (0)` / `#if FALSE` / `#if !1`) dead
    preprocessor blocks from comment-stripped C source while preserving live
    `#else` / `#elif` branches and nested preprocessor structure."""
    out = []
    dead_depth = 0
    for line in clean_src.splitlines():
        if dead_depth == 0:
            if _RE_IF_ZERO.match(line):
                dead_depth = 1
                out.append("")
                continue
            out.append(line)
        else:
            if _RE_ANY_IF.match(line):
                dead_depth += 1
            elif _RE_ANY_ENDIF.match(line):
                dead_depth -= 1
            elif dead_depth == 1 and _RE_ANY_ELSE.match(line):
                dead_depth = 0
            elif dead_depth == 1 and _RE_ANY_ELIF.match(line):
                if not _RE_ELIF_ZERO.match(line):
                    dead_depth = 0
            out.append("")
    return "\n".join(out)


def _verify_play_object_parity(
    bench_src, play_src, cfg, make_uid=None, make_gid=None, per_file_compile_cmds=None,
):
    """Verify exact symmetric ELF objects (ALL `\\x7fELF` / `*.o`), static archives
    (ALL `!<arch>\\n` / `*.a`), and preprocessed linker scripts between the
    benchmark build and PLAY=1 build (modulo allowed PLAY files and the final
    linked ROM ELF)."""
    rom_rel = pathlib.PurePosixPath(cfg.get("rom", "build/us/sm64.us.z64"))
    play_rel = pathlib.PurePosixPath(cfg.get("play_rom", "build_play/us/sm64.us.z64"))
    bench_dir = pathlib.Path(bench_src) / rom_rel.parent
    play_dir = pathlib.Path(play_src) / play_rel.parent
    if not bench_dir.is_dir() or not play_dir.is_dir():
        return "PLAY=1 object parity check failed: missing build output directory"
    allowed_objs = set()
    guard_c_rels = set()
    for rel in list((cfg.get("allowed_play_guards") or {}).keys()) + list(cfg.get("protected_files") or []):
        p = pathlib.PurePosixPath(rel)
        if p.suffix in (".c", ".s", ".S", ".cc", ".cpp"):
            allowed_objs.add(p.with_suffix(".o").as_posix())
            if p.suffix == ".c":
                guard_c_rels.add(p.as_posix())
    # Unity-build .c files that genuinely #include an allowed PLAY-guard .c file
    # (e.g. Kaze's src/audio/sequence_unity.c including src/audio/external.c)
    # inherit that file's protected #ifndef PLAY block via the shared resolver.
    if guard_c_rels:
        allowed_objs.update(
            _resolve_verified_unity_owners(
                bench_src, bench_dir, guard_c_rels,
                make_uid=make_uid, make_gid=make_gid,
                allowed_play_c_rels=guard_c_rels,
                per_file_compile_cmds=per_file_compile_cmds,
                cfg=cfg,
            ).keys()
        )
    mev_obj = (cfg.get("elf_harness_check") or {}).get("mev_object")
    if mev_obj:
        parts = pathlib.PurePosixPath(mev_obj).parts
        if len(parts) > 2 and _is_build_output_dir(parts[0]):
            allowed_objs.add(pathlib.PurePosixPath(*parts[2:]).as_posix())

    skip_linked_elfs = set()
    elf_cfg_rel = cfg.get("elf")
    if elf_cfg_rel:
        try:
            skip_linked_elfs.add(pathlib.PurePosixPath(elf_cfg_rel).relative_to(rom_rel.parent).as_posix())
        except ValueError:
            skip_linked_elfs.add(pathlib.PurePosixPath(elf_cfg_rel).name)
    play_elf_name = play_rel.with_suffix(".elf").name
    skip_linked_elfs.add(play_elf_name)
    skip_linked_elfs.add(rom_rel.with_suffix(".elf").name)

    def _collect_elfs_and_archives(out_dir):
        objs = {}
        ars = {}
        for p in sorted(out_dir.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            rel_in_dir = p.relative_to(out_dir).as_posix()
            ext = p.suffix.lower()
            try:
                with open(p, "rb") as fh:
                    head = fh.read(8)
            except OSError:
                continue
            if head.startswith(b"!<thin>\n"):
                return None, None, f"PLAY=1 object parity check failed: disallowed thin archive (!<thin>): {rel_in_dir}"
            if head.startswith(b"!<arch>\n") or ext == ".a":
                ars[rel_in_dir] = p
            elif head.startswith(b"\x7fELF") or ext == ".o":
                if rel_in_dir in skip_linked_elfs or rel_in_dir in allowed_objs:
                    continue
                objs[rel_in_dir] = p
        return objs, ars, None

    bench_objs, bench_ars, b_err = _collect_elfs_and_archives(bench_dir)
    if b_err:
        return b_err
    play_objs, play_ars, p_err = _collect_elfs_and_archives(play_dir)
    if p_err:
        return p_err

    only_bench = sorted(set(bench_objs) - set(play_objs))
    only_play = sorted(set(play_objs) - set(bench_objs))
    if only_bench or only_play:
        parts = []
        if only_bench:
            parts.append(f"only in benchmark: {', '.join(only_bench[:4])}")
        if only_play:
            parts.append(f"only in PLAY=1: {', '.join(only_play[:4])}")
        return "PLAY=1 object parity check failed: asymmetric object sets (" + "; ".join(parts) + ")"

    mismatches = []
    for rel_o in sorted(bench_objs):
        if _elf_alloc_digest(bench_objs[rel_o]) != _elf_alloc_digest(play_objs[rel_o]):
            mismatches.append(rel_o)
            if len(mismatches) >= 5:
                break
    if mismatches:
        return (
            "PLAY=1 object parity check failed: compiled code/data/relocations differ between benchmark "
            f"and PLAY=1 builds in non-harness object(s): {', '.join(mismatches)}"
        )

    if set(bench_ars) != set(play_ars):
        return "PLAY=1 object parity check failed: static archive (.a) sets differ between benchmark and PLAY=1 builds"
    for rel_a in sorted(bench_ars):
        try:
            d_bench = _ar_archive_digest(bench_ars[rel_a])
            d_play = _ar_archive_digest(play_ars[rel_a])
        except ValueError as exc:
            return f"PLAY=1 object parity check failed: archive '{rel_a}': {exc}"
        if d_bench != d_play:
            return f"PLAY=1 object parity check failed: archive '{rel_a}' differs between benchmark and PLAY=1 builds"

    bench_lds = {p.relative_to(bench_dir).as_posix(): p for p in bench_dir.glob("*.ld")}
    play_lds = {p.relative_to(play_dir).as_posix(): p for p in play_dir.glob("*.ld")}
    b_pref = rom_rel.parent.as_posix()
    p_pref = play_rel.parent.as_posix()
    for rel_ld in sorted(set(bench_lds) | set(play_lds)):
        if rel_ld not in bench_lds or rel_ld not in play_lds:
            return f"PLAY=1 object parity check failed: linker script '{rel_ld}' missing from one build"
        def _norm_ld(path_ld, pref):
            out_lines = []
            for ln in path_ld.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "mev.o" in ln:
                    continue
                out_lines.append(ln.replace(pref, "BUILD_DIR").strip())
            return "\n".join(l for l in out_lines if l)
        if _norm_ld(bench_lds[rel_ld], b_pref) != _norm_ld(play_lds[rel_ld], p_pref):
            return f"PLAY=1 object parity check failed: preprocessed linker script '{rel_ld}' differs between benchmark and PLAY=1 builds"
    return None


def _elf_obj_text_span_around(mev_obj, anchor_sym):
    """Return (anchor_offset_in_text, text_section_size) from a relocatable .o file."""
    p = pathlib.Path(mev_obj)
    if not p.is_file():
        return None
    proc = subprocess.run(["mips64-elf-nm", "-S", "--defined-only", str(p)], capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    anchor_off = None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[-1] == anchor_sym and parts[-2] in "tT":
            anchor_off = int(parts[0], 16)
            break
    if anchor_off is None:
        return None
    sp = subprocess.run(["mips64-elf-readelf", "-SW", str(p)], capture_output=True, text=True)
    if sp.returncode != 0:
        return None
    for line in sp.stdout.splitlines():
        if " .text " in line:
            # Columns after section name: Type Addr Off Size ...
            idx = line.find(" .text ")
            cols = line[idx:].split()
            if len(cols) >= 5:
                try:
                    return anchor_off, int(cols[4], 16)
                except ValueError:
                    pass
    return None


def isv_ranges(elf, symbols, mev_obj=None):
    """Address ranges ("lo:hi", hex) of the harness ISViewer write function(s).
    Covers both direct ELF symbols (GCC, incl. -ffunction-sections) and the exact
    linked mev.o .text span (SGI IDO, where static mev_isv_write is stripped from nm)."""
    if not symbols or not pathlib.Path(elf).is_file():
        return []
    proc = subprocess.run(["mips64-elf-nm", "-n", "-S", "--defined-only", str(elf)], capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    text_syms = []
    sym_addr = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[2] in "tT":
            a = int(parts[0], 16) & 0xFFFFFFFF
            text_syms.append((a, int(parts[1], 16), parts[3]))
            sym_addr[parts[3]] = a
        elif len(parts) == 3 and parts[1] in "tT":
            a = int(parts[0], 16) & 0xFFFFFFFF
            text_syms.append((a, 0, parts[2]))
            sym_addr[parts[2]] = a
    want = set(symbols)
    ranges = []
    seen = set()
    for idx, (lo, sz, name) in enumerate(text_syms):
        if name not in want:
            continue
        if sz <= 0:
            nxt = next((a for a, _, _ in text_syms[idx + 1:] if a > lo), lo + 1024)
            sz = max(8, min(nxt - lo, 4096))
        else:
            sz = max(8, sz)
        r = f"{lo:x}:{lo + sz:x}"
        if r not in seen:
            seen.add(r)
            ranges.append(r)
    if mev_obj is not None and "mev_init" in sym_addr:
        span = _elf_obj_text_span_around(mev_obj, "mev_init")
        if span is not None:
            off_init, text_sz = span
            if text_sz > 0 and sym_addr["mev_init"] >= off_init:
                mev_lo = sym_addr["mev_init"] - off_init
                mev_hi = mev_lo + text_sz
                r = f"{mev_lo:x}:{mev_hi:x}"
                if r not in seen:
                    seen.add(r)
                    ranges.append(r)
    return ranges[:4]


def isv_metadata(elf, symbols, mev_obj=None):
    """Return {"ranges": [...], "obs_vaddr": hex?, "au_range": "lo:hi"?} from linked ELF.
    Prefers exact `mev_isv_write` PC span; also binds `sMevObs` and `sMevAudioStorage`
    addresses so @mev lines cannot spoof observation or audio pointers."""
    ranges = isv_ranges(elf, symbols, mev_obj=mev_obj)
    out = {"ranges": ranges}
    if not pathlib.Path(elf).is_file():
        return out
    proc = subprocess.run(["mips64-elf-nm", "-S", "--defined-only", str(elf)], capture_output=True, text=True)
    if proc.returncode != 0:
        return out
    obs_addr = None
    au_addr = None
    au_size = 0
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4:
            a, sz, _st, name = int(parts[0], 16) & 0xFFFFFFFF, int(parts[1], 16), parts[2], parts[3]
        elif len(parts) == 3:
            a, sz, _st, name = int(parts[0], 16) & 0xFFFFFFFF, 0, parts[1], parts[2]
        else:
            continue
        if name == "sMevObs":
            obs_addr = a
        elif name == "sMevAudioStorage":
            au_addr = a
            au_size = sz
    if obs_addr is not None:
        out["obs_vaddr"] = f"{obs_addr:x}"
    if au_addr is not None:
        pa_lo = au_addr & 0x1FFFFFFF
        span = max(au_size, 4352 + 32)
        out["au_range"] = f"{pa_lo:x}:{pa_lo + span:x}"
    return out


def idle_ranges(elf, symbols):
    """Address ranges ("lo:hi", hex) of the named idle functions in the ELF.

    CPU time spent executing inside them is time the CPU only waited (for the
    RCP, or for the next frame), and is excluded from CPU busy time.
    Raises `ValueError` (honest invalid build -> 0.0) when a required idle symbol
    is missing from the candidate ELF, and `GraderError` only if `nm` itself fails.
    """
    if not symbols:
        return []
    nm_bin = shutil.which("mips64-elf-nm") or shutil.which("nm")
    if not nm_bin:
        raise GraderError("mips64-elf-nm unavailable for idle symbol lookup")
    proc = subprocess.run([nm_bin, "-S", "--defined-only", str(elf)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise GraderError(f"{nm_bin} failed on {elf} (rc={proc.returncode})")
    found = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3] in symbols and parts[2] in "tT":
            lo = int(parts[0], 16) & 0xFFFFFFFF
            sz = max(8, min(int(parts[1], 16), 256))
            found[parts[3]] = f"{lo:x}:{lo + sz:x}"
    missing = [s for s in symbols if s not in found]
    if missing:
        raise ValueError(f"missing required idle symbol(s) in {pathlib.Path(elf).name}: {missing}")
    return [found[s] for s in symbols]


# ----------------------------------------------------------------------- run

def run_workload(rom, replay, frames, out_dir, max_fields, timeout, clear_stale=True, require_isv=False, fast_jit=False, metrics_only=False):
    out_dir = pathlib.Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    if clear_stale:
        # The submission build runs in this container and shares /tmp, and n64run
        # keeps its ares settings/saves there; clear them so a planted ares home
        # cannot influence the emulator.
        for stale in ("/tmp/n64run-home", "/tmp/n64run-saves"):
            shutil.rmtree(stale, ignore_errors=True)
    cmd = ["n64run", "--rom", str(rom), "--replay", str(replay), "--out", str(out_dir),
           "--frames", str(frames), "--max-fields", str(max_fields)]
    if fast_jit:
        cmd += ["--fast-jit"]
    if metrics_only:
        cmd += ["--metrics-only"]
    idle_file = pathlib.Path(rom).with_suffix(".idle.json")
    for r in (json.loads(idle_file.read_text()) if idle_file.exists() else []):
        cmd += ["--idle-range", r]
    isv_file = pathlib.Path(rom).with_suffix(".isv.json")
    if isv_file.exists():
        raw_isv = json.loads(isv_file.read_text())
        if isinstance(raw_isv, dict):
            isv_list = raw_isv.get("ranges") or []
            for r in isv_list:
                cmd += ["--isv-range", r]
            if raw_isv.get("obs_vaddr"):
                cmd += ["--obs-vaddr", str(raw_isv["obs_vaddr"])]
            if raw_isv.get("au_range"):
                cmd += ["--au-range", str(raw_isv["au_range"])]
        else:
            isv_list = raw_isv if isinstance(raw_isv, list) else []
            for r in isv_list:
                cmd += ["--isv-range", r]
        if require_isv and not isv_list:
            raise GraderError(f"empty built.isv.json alongside {rom}")
    elif require_isv:
        raise GraderError(f"missing built.isv.json alongside {rom}")
    run_env = dict(os.environ)
    run_env.setdefault("MESA_SHADER_CACHE_DIR", "/tmp/mev-mesa-cache")
    run_env.setdefault("MESA_SHADER_CACHE_MAX_SIZE", "256M")
    run_env.setdefault("LP_NUM_THREADS", "4")
    pathlib.Path(run_env["MESA_SHADER_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(cmd, env=run_env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "host_timeout"}
    (out_dir / "stderr.txt").write_text("\n".join(
        l for l in proc.stderr.splitlines() if "Stalled compile" not in l))
    shutil.rmtree(out_dir / "home", ignore_errors=True)
    shutil.rmtree(out_dir / "saves", ignore_errors=True)
    result_path = out_dir / "result.json"
    if proc.returncode < 0 or not result_path.exists():
        raise GraderError(f"n64run died (code {proc.returncode}) on {replay}")
    return json.loads(result_path.read_text())


def load_run(out_dir):
    out_dir = pathlib.Path(out_dir)
    rows = [json.loads(l) for l in (out_dir / "frames.jsonl").read_text().splitlines() if l]
    return {
        "rows": rows,
        "result": json.loads((out_dir / "result.json").read_text()),
        "obs": (out_dir / "obs.bin").read_bytes(),
        "audio": (out_dir / "audio.bin").read_bytes(),
        "video_path": out_dir / "video.bin",
    }


# ------------------------------------------------------------------- metrics

def busy_rsp(row):
    return row["rsp_cycles"] - row["rsp_halted_cycles"]


def rdram_bytes(row):
    return sum(sum(row["rdram"].get(d, (0, 0))) for d in HW_DEVICES)


def _delta_mean(rows, key):
    if len(rows) < 2 or key not in rows[0]:
        return 0.0
    return float((rows[-1][key] - rows[0][key]) / (len(rows) - 1))


# Clock domains (verified against ares: master clock 187.5 MHz, CPU instruction
# = 2 master clocks, RSP cycle = 3 master clocks).
CPU_CYCLES_PER_MS = 93_750.0      # count_ticks / cpu_idle_cycles: VR4300 cycles (93.75 MHz)
RSP_UNITS_PER_MS = 187_500.0      # rsp_cycles: master clocks (RSP runs at 62.5 MHz)
RDP_CYCLES_PER_MS = 62_500.0      # rdp_cycles: modelled RDP cycles (62.5 MHz)
# Effective sustained mixed-master N64 RDRAM throughput (peak burst is 500 MB/s,
# but mixed CPU cachelines + 2D triangle spans + R/W turnarounds sustain ~250 MB/s).
RDRAM_BYTES_PER_MS = 250_000.0
FIELD_MS = 1000.0 / 60.0
# Bus-coupled CPU contention: ares already charges uncontended cache fills (40/48
# cycles). On real hardware, extra wait cycles per CPU bus transaction rise with
# concurrent RCP RDRAM traffic (SP DMA + DP DMA + DP Draw + PI/SI DMA) plus
# continuous 60 Hz VI scanout. Coupling contention to RCP traffic ensures that
# real bandwidth/fillrate wins (ra-zb-opa, F3DEX2, TMEM batching) reduce CPU
# bus stalls just as on console.
BUS_CONTENTION_BASE_CYCLES = 4.0
BUS_CONTENTION_PER_MB_RCP = 6.0
RCP_BUS_DEVICES = ("SP DMA", "PI DMA", "SI DMA", "DP DMA", "DP Draw")
# Symmetric RDP RDRAM burst turnaround & bus contention (62.5 MHz gclk per 32B
# DP DMA / DP Draw RDRAM burst): models RDRAM packet/read-write span turnarounds
# plus MI/RI contention from concurrent CPU + SP + PI/SI + 60 Hz VI scanout traffic,
# matching real-N64 DPC_PIPEBUSY_REG behavior on fill-heavy scenes (e.g. JRB).
DP_BUS_DEVICES = ("DP DMA", "DP Draw")
RDP_BUS_BASE_CYCLES = 3.5
RDP_BUS_PER_MB_OTHER = 2.5


def rcp_rdram_bytes(row):
    return sum(sum(row["rdram"].get(d, (0, 0))) for d in RCP_BUS_DEVICES)


def dp_rdram_bytes(row):
    return sum(sum(row["rdram"].get(d, (0, 0))) for d in DP_BUS_DEVICES)


def metrics(run):
    """Per-frame costs over frames 1..N-1 (frame 0 includes boot and setup).

    The benchmark build runs each frame's stages one after another. On a
    console, SM64 overlaps them: the CPU builds frame N+1 while the RSP and RDP
    draw frame N, all sharing RDRAM alongside continuous 60 Hz VI scanout. So a
    frame's console cost is estimated as the busiest unit: max(CPU, RSP busy,
    RDP busy, RDRAM time at sustained bandwidth). CPU time excludes the idle
    thread (waiting for the RCP) and adds bus-coupled contention per CPU bus
    transaction proportional to concurrent RCP RDRAM traffic. The RDP model
    includes 4-bank x 2 KB RDRAM page-miss cycles (see spec/MEASUREMENT.md).
    """
    rows = run["rows"]
    if len(rows) < 2:
        raise GraderError(f"need at least 2 frames to compute per-frame metrics (got {len(rows)})")
    d = lambda key: np.array([b.get(key, 0) - a.get(key, 0) for a, b in zip(rows, rows[1:])], dtype=np.float64)
    ticks = d("count_ticks")
    idle = d("cpu_idle_cycles")
    cpu_busy = ticks - idle
    bus_events = (d("icache_misses") + d("dcache_misses") + d("dcache_writebacks")
                  + d("uncached_reads") + d("uncached_writes"))
    rsp = np.array([busy_rsp(b) - busy_rsp(a) for a, b in zip(rows, rows[1:])], dtype=np.float64)
    rdp = d("rdp_cycles")
    traffic = np.array([rdram_bytes(b) - rdram_bytes(a) for a, b in zip(rows, rows[1:])], dtype=np.float64)
    rcp_traffic = np.array([rcp_rdram_bytes(b) - rcp_rdram_bytes(a) for a, b in zip(rows, rows[1:])], dtype=np.float64)
    dp_traffic = np.array([dp_rdram_bytes(b) - dp_rdram_bytes(a) for a, b in zip(rows, rows[1:])], dtype=np.float64)
    # Continuous 60 Hz VI scanout (two fields per 30 Hz logical frame) is not
    # charged during unthrottled n64run; add its framebuffer read bandwidth here.
    fb_w, fb_h, fb_bpp = rows[0]["fb"]
    vi_bytes_per_frame = float(2 * fb_w * fb_h * (fb_bpp // 8))
    contention_cycles = BUS_CONTENTION_BASE_CYCLES + BUS_CONTENTION_PER_MB_RCP * (rcp_traffic / 1_000_000.0)
    cpu_eff = cpu_busy + contention_cycles * bus_events
    other_bus_mb = (traffic - dp_traffic + vi_bytes_per_frame) / 1_000_000.0
    rdp_bus_cycles = (dp_traffic / 32.0) * (RDP_BUS_BASE_CYCLES + RDP_BUS_PER_MB_OTHER * other_bus_mb)
    rdp_eff = rdp + rdp_bus_cycles
    last, first = rows[-1], rows[0]
    per_device = {dev: (sum(last["rdram"].get(dev, (0, 0))) - sum(first["rdram"].get(dev, (0, 0)))) / (len(rows) - 1)
                  for dev in HW_DEVICES}
    cpu_ms_f = cpu_eff / CPU_CYCLES_PER_MS
    rsp_ms_f = rsp / RSP_UNITS_PER_MS
    rdp_ms_f = rdp_eff / RDP_CYCLES_PER_MS
    mem_ms_f = (traffic + vi_bytes_per_frame) / RDRAM_BYTES_PER_MS
    console_ms = np.maximum.reduce([cpu_ms_f, rsp_ms_f, rdp_ms_f, mem_ms_f])
    bottleneck = np.argmax(np.stack([cpu_ms_f, rsp_ms_f, rdp_ms_f, mem_ms_f]), axis=0)
    # Displayed rate with SM64's 30 Hz game logic: a frame is shown on the first
    # video field after it completes, and never sooner than two fields.
    fields = np.maximum(2, np.ceil(console_ms / FIELD_MS - 1e-9))
    est_console_ms = float(console_ms.mean())
    return {
        "frame_ticks": float(ticks.mean()),
        "frame_ticks_p99": float(np.percentile(ticks, 99)),
        "cpu_busy_cycles": float(cpu_busy.mean()),
        "cpu_effective_cycles": float(cpu_eff.mean()),
        "cpu_bus_contention_cycles": float((contention_cycles * bus_events).mean()),
        "cpu_idle_cycles": float(idle.mean()),
        "frame_ms": float(ticks.mean() / CPU_CYCLES_PER_MS),
        "cpu_ms": float(cpu_ms_f.mean()),
        "cpu_cycles": float(cpu_eff.mean()),
        "rsp_busy": float(rsp.mean()),
        "rsp_ms": float(rsp_ms_f.mean()),
        "rsp_gfx_ms": float(_delta_mean(rows, "rsp_gfx_cycles") / RSP_UNITS_PER_MS),
        "rsp_aud_ms": float(_delta_mean(rows, "rsp_aud_cycles") / RSP_UNITS_PER_MS),
        "rdp_busy": float(rdp.mean()),
        "rdp_effective_cycles": float(rdp_eff.mean()),
        "rdp_bus_contention_cycles": float(rdp_bus_cycles.mean()),
        "rdp_ms": float(rdp_ms_f.mean()),
        "mem_ms": float(mem_ms_f.mean()),
        "bottleneck_share": {name: float((bottleneck == i).mean()) for i, name in enumerate(("cpu", "rsp", "rdp", "rdram"))},
        "rdp_fill_cycles": _delta_mean(rows, "rdp_fill_cycles"),
        "rdp_fill_imrd_cycles": _delta_mean(rows, "rdp_fill_imrd_cycles"),
        "rdp_fill_2cycle_cycles": _delta_mean(rows, "rdp_fill_2cycle_cycles"),
        "rdp_fill_decal_cycles": _delta_mean(rows, "rdp_fill_decal_cycles"),
        "rdp_fill_copy_cycles": _delta_mean(rows, "rdp_fill_copy_cycles"),
        "rdp_color_addr": int(last.get("rdp_color_addr", 0)),
        "rdp_z_addr": int(last.get("rdp_z_addr", 0)),
        "rdp_page_miss_cycles": _delta_mean(rows, "rdp_page_miss_cycles"),
        "rdp_rdram_page_misses": _delta_mean(rows, "rdp_rdram_page_misses"),
        "rdp_tmem_cycles": _delta_mean(rows, "rdp_tmem_cycles"),
        "rdp_sync_cycles": _delta_mean(rows, "rdp_sync_cycles"),
        "rdp_triangles": _delta_mean(rows, "rdp_triangles"),
        "rdp_pixels": _delta_mean(rows, "rdp_pixels"),
        "rdp_z_rejected_pixels": _delta_mean(rows, "rdp_z_rejected_pixels"),
        "rdp_tmem_loads": _delta_mean(rows, "rdp_tmem_loads"),
        "rdp_tmem_bytes": _delta_mean(rows, "rdp_tmem_bytes"),
        "rdp_syncs": _delta_mean(rows, "rdp_syncs"),
        "est_console_ms": est_console_ms,
        "est_console_p99_ms": float(np.percentile(console_ms, 99)),
        "est_fps": float(1000.0 / max(est_console_ms, 1e-9)),
        "est_fps_30hz": float(60.0 * len(fields) / fields.sum()),
        "frames_over_33ms": float((console_ms > 2 * FIELD_MS).mean()),
        "frames_under_16ms": float((console_ms <= FIELD_MS).mean()),
        "rdram_bytes": float(traffic.mean()),
        "rdram_bytes_by_device": per_device,
        "dcache_misses": _delta_mean(rows, "dcache_misses"),
        "icache_misses": _delta_mean(rows, "icache_misses"),
        "dcache_writebacks": _delta_mean(rows, "dcache_writebacks"),
        "uncached_reads": _delta_mean(rows, "uncached_reads"),
        "uncached_writes": _delta_mean(rows, "uncached_writes"),
        "cache_uncached_ops": int(run["result"].get("cache_uncached_ops", 0)),
        "cache_cde_unaligned_ops": int(run["result"].get("cache_cde_unaligned_ops", 0)),
        "cache_kseg1_dirty_synonyms": int(run["result"].get("cache_kseg1_dirty_synonyms", 0)),
        "pi_direct_cpu_reads": int(run["result"].get("pi_direct_cpu_reads", 0)),
        "pi_direct_cpu_reads_delta": int(last.get("pi_direct_cpu_reads", 0)) - int(first.get("pi_direct_cpu_reads", 0)),
        "sp_aud_dma_writes": int(run["result"].get("sp_aud_dma_writes", 0)),
        "sp_aud_dma_writes_delta": int(last.get("sp_aud_dma_writes", 0)) - int(first.get("sp_aud_dma_writes", 0)),
        "sp_dmem_coherence_errors": int(run["result"].get("sp_dmem_coherence_errors", run["result"].get("dcache_coherence_errors", 0))),
        "rdram_dma_coherence_errors": int(run["result"].get("rdram_dma_coherence_errors", 0)),
        "rdp_imrd_ub_pixels": int(run["result"].get("rdp_imrd_ub_pixels", 0)),
        "rdp_missing_sync_hazards": int(run["result"].get("rdp_missing_sync_hazards", 0)),
        "rdp_missing_sync_hazards_delta": int(last.get("rdp_missing_sync_hazards", 0)) - int(first.get("rdp_missing_sync_hazards", 0)),
        "isv_unauthorized_writes": int(run["result"].get("isv_unauthorized_writes", 0)),
        "dcache_coherence_errors": int(run["result"].get("dcache_coherence_errors", 0)),
        "oob_rdram_accesses": int(run["result"].get("oob_rdram_accesses", 0)),
        "footprint_bytes": run["result"]["footprint_bytes"],
        "highest_byte": (run["result"]["highest_line"] + 1) * 16,
    }


# --------------------------------------------------------------- comparisons

def _max_abs_diff(a, b):
    if isinstance(a, list):
        best = 0.0
        for x, y in zip(a, b):
            fx, fy = float(x), float(y)
            if not (math.isfinite(fx) and math.isfinite(fy)):
                return math.nan
            d = abs(fx - fy)
            if d > best:
                best = d
        return best
    fa, fb = float(a), float(b)
    if not (math.isfinite(fa) and math.isfinite(fb)):
        return math.nan
    return abs(fa - fb)


def compare_obs(ref, cand, frames, schema_name="sm64", cfg=None):
    if len(ref) != len(cand):
        return {
            "pass": False, "frame": 0, "field": "obs_bytes", "ref": len(ref), "cand": len(cand),
            "gameplay_score": 0.0, "failed_frames": frames,
        }
    n = len(ref) // frames
    gcfg = (cfg or {}).get("gameplay", {})
    if ref == cand:
        if gcfg.get("mode", "bit_exact") == "player_equivalence":
            return {"pass": True, "max_pos_drift": 0.0, "gameplay_score": 1.0, "failed_frames": 0}
        return {"pass": True, "gameplay_score": 1.0, "failed_frames": 0}
    if gcfg.get("mode", "bit_exact") != "player_equivalence":
        first_fail = None
        failed_frames = 0
        for i in range(frames):
            r, c = ref[i * n:(i + 1) * n], cand[i * n:(i + 1) * n]
            if r != c:
                failed_frames += 1
                if first_fail is None:
                    diff = contract.first_difference(r, c, schema_name)
                    first_fail = {"frame": i, "field": diff[0], "ref": diff[1], "cand": diff[2]}
        score = round(float(frames - failed_frames) / float(max(frames, 1)), 6)
        if first_fail is not None:
            return {"pass": False, **first_fail, "gameplay_score": score, "failed_frames": failed_frames}
        return {"pass": True, "gameplay_score": 1.0, "failed_frames": 0}

    exact_fields = gcfg.get("exact_fields", ["frame", "level_area"])
    win_fields = gcfg.get("window_exact_fields", ["mario_stats", "mario_action"])
    win = int(gcfg.get("window_frames", 1))
    float_tols = gcfg.get("float_tolerances", {})
    actor_tol = gcfg.get("actor_tolerance")
    actor_radius = float(gcfg.get("actor_radius", float("inf")))

    fast = _get_fast_video()
    tol_floor = float(float_tols.get("mario_floor_height", 0.0))
    tol_ceil = float(float_tols.get("mario_ceil_height", tol_floor))
    ang_tol_cfg = int(gcfg.get("angle_tolerance", 4))
    check_rng = 1 if "rng" in exact_fields else 0
    can_fast_obs = (
        fast is not None
        and not (cfg or {}).get("_disable_fast_obs")
        and schema_name == "sm64" and n == 4224
        and set(exact_fields) <= {"frame", "level_area", "rng", "mario_stats", "mario_action", "mario_flags", "actor_count"}
        and not win_fields
        and set(float_tols) <= {"mario_pos", "mario_vel", "mario_floor_height", "mario_ceil_height", "cam_pos", "cam_focus"}
    )
    use_v3 = can_fast_obs and hasattr(fast, "compare_obs_sm64_fast_v3")
    use_v2 = (not use_v3) and can_fast_obs and (not check_rng) and hasattr(fast, "compare_obs_sm64_fast_v2")
    use_v1 = (not use_v3) and (not use_v2) and can_fast_obs and (not check_rng) and hasattr(fast, "compare_obs_sm64_fast") and tol_ceil == tol_floor and ang_tol_cfg == 4
    if use_v3 or use_v2 or use_v1:
        out_pass = ctypes.c_int(0)
        out_failed = ctypes.c_int(0)
        out_first = ctypes.c_int(-1)
        out_score = ctypes.c_double(0.0)
        out_drift = ctypes.c_double(0.0)
        if use_v3:
            rc = fast.compare_obs_sm64_fast_v3(
                ref, cand, int(frames),
                float(float_tols.get("mario_pos", 0.0)),
                float(float_tols.get("mario_vel", 0.0)),
                tol_floor,
                tol_ceil,
                float(float_tols.get("cam_pos", 0.0)),
                float(float_tols.get("cam_focus", 0.0)),
                ang_tol_cfg,
                float(actor_tol) if actor_tol is not None else -1.0,
                float(actor_radius),
                check_rng,
                ctypes.byref(out_pass), ctypes.byref(out_failed),
                ctypes.byref(out_first), ctypes.byref(out_score), ctypes.byref(out_drift),
            )
        elif use_v2:
            rc = fast.compare_obs_sm64_fast_v2(
                ref, cand, int(frames),
                float(float_tols.get("mario_pos", 0.0)),
                float(float_tols.get("mario_vel", 0.0)),
                tol_floor,
                tol_ceil,
                float(float_tols.get("cam_pos", 0.0)),
                float(float_tols.get("cam_focus", 0.0)),
                ang_tol_cfg,
                float(actor_tol) if actor_tol is not None else -1.0,
                float(actor_radius),
                ctypes.byref(out_pass), ctypes.byref(out_failed),
                ctypes.byref(out_first), ctypes.byref(out_score), ctypes.byref(out_drift),
            )
        else:
            rc = fast.compare_obs_sm64_fast(
                ref, cand, int(frames),
                float(float_tols.get("mario_pos", 0.0)),
                float(float_tols.get("mario_vel", 0.0)),
                tol_floor,
                float(float_tols.get("cam_pos", 0.0)),
                float(float_tols.get("cam_focus", 0.0)),
                float(actor_tol) if actor_tol is not None else -1.0,
                float(actor_radius),
                ctypes.byref(out_pass), ctypes.byref(out_failed),
                ctypes.byref(out_first), ctypes.byref(out_score), ctypes.byref(out_drift),
            )
        if rc == 0:
            if out_pass.value == 1:
                return {
                    "pass": True,
                    "max_pos_drift": float(out_drift.value),
                    "gameplay_score": 1.0,
                    "failed_frames": 0,
                }
            ff = max(0, min(frames - 1, int(out_first.value)))
            one = compare_obs(
                ref[ff * n:(ff + 1) * n], cand[ff * n:(ff + 1) * n],
                1, schema_name, {**cfg, "_disable_fast_obs": True} if cfg else {"_disable_fast_obs": True},
            )
            detail = {k: v for k, v in one.items() if k not in ("pass", "gameplay_score", "failed_frames", "max_pos_drift")}
            detail["frame"] = ff
            return {
                "pass": False,
                **detail,
                "gameplay_score": float(out_score.value),
                "failed_frames": int(out_failed.value),
                "max_pos_drift": float(out_drift.value),
            }

    ref_frames = [contract.decode(ref[i * n:(i + 1) * n], schema_name) for i in range(frames)]
    cand_frames = [contract.decode(cand[i * n:(i + 1) * n], schema_name) for i in range(frames)]
    worst_drift = 0.0
    first_fail = None
    failed_frames = 0
    score_sum = 0.0

    for i in range(frames):
        rf, cf = ref_frames[i], cand_frames[i]
        frame_exact_ok = True
        frame_failed = False
        for fname in exact_fields:
            if cf.get(fname) != rf.get(fname):
                frame_exact_ok = False
                frame_failed = True
                if first_fail is None:
                    first_fail = {"frame": i, "field": fname, "ref": rf.get(fname), "cand": cf.get(fname)}
        lo, hi = max(0, i - win), min(frames - 1, i + win)
        for fname in win_fields:
            cval = cf.get(fname)
            if not any(cval == ref_frames[j].get(fname) for j in range(lo, hi + 1)):
                frame_exact_ok = False
                frame_failed = True
                if first_fail is None:
                    first_fail = {"frame": i, "field": fname, "ref": rf.get(fname), "cand": cval}
        max_excess_ratio = 0.0
        for fname, tol in float_tols.items():
            d = _max_abs_diff(rf.get(fname, 0.0), cf.get(fname, 0.0))
            ftol = max(float(tol), 1e-9)
            if not math.isfinite(d):
                frame_failed = True
                max_excess_ratio = math.inf
                if first_fail is None:
                    first_fail = {"frame": i, "field": fname, "ref": rf.get(fname), "cand": cf.get(fname),
                                  "diff": None, "tolerance": tol}
            else:
                if fname == "mario_pos" and d > worst_drift:
                    worst_drift = d
                if d > ftol:
                    frame_failed = True
                    r = d / ftol
                    if r > max_excess_ratio:
                        max_excess_ratio = r
                    if first_fail is None:
                        first_fail = {"frame": i, "field": fname, "ref": rf.get(fname), "cand": cf.get(fname),
                                      "diff": round(d, 4), "tolerance": tol}
        # Angle tolerance for SM64 mario_angles[3] (s16 wrapped mod 65536, <= 4 units ~ 0.02 deg)
        if schema_name == "sm64" and "mario_angles" in rf and "mario_angles" in cf:
            ang_tol = int(gcfg.get("angle_tolerance", 4))
            r_ang = rf.get("mario_angles") or []
            c_ang = cf.get("mario_angles") or []
            max_ad = 0
            for ra, ca in zip(r_ang, c_ang):
                diff = ((int(ra) - int(ca) + 32768) % 65536) - 32768
                if abs(diff) > max_ad:
                    max_ad = abs(diff)
            if max_ad > ang_tol:
                frame_failed = True
                r_ang_ex = max_ad / max(float(ang_tol), 1.0)
                if r_ang_ex > max_excess_ratio:
                    max_excess_ratio = r_ang_ex
                if first_fail is None:
                    first_fail = {"frame": i, "field": "mario_angles", "ref": r_ang, "cand": c_ang,
                                  "diff": max_ad, "tolerance": ang_tol}
        actor_miss = False
        if actor_tol is not None:
            miss = _unmatched_actor(rf, cf, float(actor_tol), actor_radius)
            if miss is not None:
                actor_miss = True
                frame_failed = True
                if first_fail is None:
                    first_fail = {"frame": i, "field": "actors", "ref": miss, "cand": None,
                                  "tolerance": actor_tol, "radius": actor_radius}
        if frame_failed:
            failed_frames += 1
        if not frame_exact_ok or not math.isfinite(max_excess_ratio):
            fscore = 0.0
        else:
            fscore = 1.0 if max_excess_ratio <= 1.0 else (1.0 / (1.0 + (max_excess_ratio ** 4)))
            if actor_miss:
                fscore *= 0.5
        score_sum += fscore

    # Final frame stats must match without window slack so coins/health/stars at route end are exact.
    if "mario_stats" in win_fields and cand_frames[-1].get("mario_stats") != ref_frames[-1].get("mario_stats"):
        if first_fail is None:
            first_fail = {"frame": frames - 1, "field": "mario_stats",
                          "ref": ref_frames[-1].get("mario_stats"), "cand": cand_frames[-1].get("mario_stats")}
        failed_frames = max(failed_frames, 1)
        score_sum = max(0.0, score_sum - 1.0)

    gp_score = round(score_sum / float(max(frames, 1)), 6)
    if first_fail is not None:
        return {
            "pass": False,
            **first_fail,
            "gameplay_score": gp_score,
            "failed_frames": failed_frames,
            "max_pos_drift": round(worst_drift, 4),
        }
    return {"pass": True, "max_pos_drift": round(worst_drift, 4), "gameplay_score": 1.0, "failed_frames": 0}


def _unmatched_actor(rf, cf, tol, radius):
    """Every reference actor within `radius` of Mario must have a candidate
    actor with the same action/state and a position within `tol`. Actors are
    matched as an unordered set: object-list order is an allocator detail the
    player never sees. Farther actors are not checked, so hibernating distant
    objects stays legal. Returns the first unmatched reference actor, or None.
    The harness records at most len(actor_state) actors in list order; past
    that the two builds may record different subsets, so such frames are only
    checked by actor_count."""
    count = rf.get("actor_count", 0)
    cap = len(rf.get("actor_state", []))
    if count != cf.get("actor_count") or count > cap:
        return None
    rp = np.asarray(rf["actor_pos"][:3 * count], dtype=np.float64).reshape(count, 3)
    cp = np.asarray(cf["actor_pos"][:3 * count], dtype=np.float64).reshape(count, 3)
    rs, cs = rf["actor_state"][:count], cf["actor_state"][:count]
    if rs == cs and np.abs(rp - cp).max(initial=0.0) <= tol:
        return None
    near = np.linalg.norm(rp - np.asarray(rf["mario_pos"], dtype=np.float64), axis=1) <= radius
    near_idx = [int(a) for a in np.flatnonzero(near)]
    if not near_idx:
        return None
    close = np.abs(rp[:, None, :] - cp[None, :, :]).max(axis=2) <= tol
    adj = {
        a: [int(b) for b in np.flatnonzero(close[a]) if cs[b] == rs[a]]
        for a in near_idx
    }
    # Exact bipartite maximum matching (Kuhn's augmenting-path DFS) so nearby
    # identical-state actors never falsely fail due to greedy matching order.
    match_b = {}

    def _augment(u, seen):
        for v in adj[u]:
            if v in seen:
                continue
            seen.add(v)
            if v not in match_b or _augment(match_b[v], seen):
                match_b[v] = u
                return True
        return False

    for a in near_idx:
        if not _augment(a, set()):
            return {"state": rs[a], "pos": rp[a].tolist()}
    return None


def decode_rgba16(buf, w, h):
    a = np.frombuffer(buf, dtype=">u2").reshape(h, w).astype(np.int16)
    return np.stack([(a >> 11) & 31, (a >> 6) & 31, (a >> 1) & 31], axis=-1)


def decode_rgba32(buf, w, h):
    a = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4).astype(np.int16)
    # Scale 8-bit channels onto 5-bit [0..31] units so channel_tolerance applies uniformly.
    return a[:, :, :3] >> 3


def decode_frame(buf, w, h, bpp):
    return decode_rgba32(buf, w, h) if bpp == 32 else decode_rgba16(buf, w, h)


def unmatched(a, b, tol):
    """Pixels of a with no pixel within tol (per channel) in b's 3x3 neighbourhood."""
    h, w, _ = a.shape
    pad = np.pad(b, ((1, 1), (1, 1), (0, 0)), mode="edge")
    best = np.full((h, w), 1 << 14, dtype=np.int16)
    for dy in range(3):
        for dx in range(3):
            d = np.abs(a - pad[dy:dy + h, dx:dx + w]).max(axis=-1)
            np.minimum(best, d, out=best)
    return best > tol


def mismatch(a, b, tol):
    """Pixels where a and b disagree beyond tolerance, in either direction."""
    return unmatched(a, b, tol) | unmatched(b, a, tol)


def reference_variants(entry, fallback=()):
    """Which stored video holds each accepted variant for one workload.

    A dict {"combo": stored}, where "" means the combination renders exactly
    like the baseline. Caches written before deduplication stored a plain list
    of variant ids (one video each), either per workload or once for the whole
    cache; both are still read."""
    v = entry.get("variants")
    if isinstance(v, dict):
        return v
    if isinstance(v, list):
        return {name: name for name in v}
    return {name: name for name in fallback}


def _reference_frame_sets(ref_dir, variants, frames, w, h, bpp):
    """Distinct reference frames per frame index: index 0 is the original
    picture, the rest are accepted variants.

    Each distinct picture counts once (a minimum over duplicates is unchanged),
    so grading memory is bounded by the distinct frames rather than one whole
    video per accepted combination, and repeated comparisons are skipped. The
    storage deduplication already collapsed identical combinations; this also
    collapses frames a variant shares with the original or another variant."""
    size = w * h * bpp // 8
    files = [ref_dir / "video.bin.z"] + [ref_dir / f"video.{v}.bin.z"
                                         for v in sorted(set(variants.values()) - {""})]
    seen = [dict() for _ in range(frames)]
    out = [[] for _ in range(frames)]
    for path in files:
        video = zlib.decompress(path.read_bytes())
        for i in range(frames):
            frame = video[i * size:(i + 1) * size]
            key = hashlib.sha1(frame, usedforsecurity=False).digest()
            if key not in seen[i]:
                seen[i][key] = True
                out[i].append(frame)
        del video
    return out


_FAST_VIDEO_LIB = None
_FAST_VIDEO_CHECKED = False


def _get_fast_video():
    global _FAST_VIDEO_LIB, _FAST_VIDEO_CHECKED
    if not _FAST_VIDEO_CHECKED:
        _FAST_VIDEO_CHECKED = True
        candidates = [
            pathlib.Path(__file__).with_name("_fast_video.so"),
            pathlib.Path("/opt/mario-eval/grader/_fast_video.so"),
        ]
        so = next((p for p in candidates if p.is_file()), None)
        if so is not None:
            cpp = so.with_name("fast_video.cpp")
            if cpp.is_file() and cpp.stat().st_mtime > so.stat().st_mtime + 1.0:
                so = None
        if so is not None:
            lib = ctypes.CDLL(str(so))
            base_args = [
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_char_p),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_double,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.compare_video_fast.argtypes = base_args
            lib.compare_video_fast.restype = ctypes.c_int
            if hasattr(lib, "compare_video_consistent"):
                lib.compare_video_consistent.argtypes = base_args + [ctypes.POINTER(ctypes.c_int)]
                lib.compare_video_consistent.restype = ctypes.c_int
            if hasattr(lib, "compare_video_v3"):
                v3_args = base_args + [
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                ]
                lib.compare_video_v3.argtypes = v3_args
                lib.compare_video_v3.restype = ctypes.c_int
                if hasattr(lib, "compare_video_v4"):
                    lib.compare_video_v4.argtypes = v3_args + [ctypes.POINTER(ctypes.c_uint64)]
                    lib.compare_video_v4.restype = ctypes.c_int
                if hasattr(lib, "compare_video_v5"):
                    lib.compare_video_v5.argtypes = v3_args + [
                        ctypes.POINTER(ctypes.c_uint64),
                        ctypes.POINTER(ctypes.c_double),
                    ]
                    lib.compare_video_v5.restype = ctypes.c_int
            if hasattr(lib, "compare_obs_sm64_fast_v3"):
                lib.compare_obs_sm64_fast_v3.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                ]
                lib.compare_obs_sm64_fast_v3.restype = ctypes.c_int
            if hasattr(lib, "compare_obs_sm64_fast_v2"):
                lib.compare_obs_sm64_fast_v2.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                ]
                lib.compare_obs_sm64_fast_v2.restype = ctypes.c_int
            if hasattr(lib, "compare_obs_sm64_fast"):
                lib.compare_obs_sm64_fast.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                ]
                lib.compare_obs_sm64_fast.restype = ctypes.c_int
            if hasattr(lib, "scan_elf_mips_words"):
                lib.scan_elf_mips_words.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                ]
                lib.scan_elf_mips_words.restype = ctypes.c_int
            if hasattr(lib, "scan_elf_mips_v5"):
                lib.scan_elf_mips_v5.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                ]
                lib.scan_elf_mips_v5.restype = ctypes.c_int
            if hasattr(lib, "audit_prefilter_tree"):
                lib.audit_prefilter_tree.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_size_t),
                ]
                lib.audit_prefilter_tree.restype = ctypes.c_int
            _FAST_VIDEO_LIB = lib
    return _FAST_VIDEO_LIB


def _luma_and_uniform_py(rgb5):
    """5-bit RGB -> expanded 8-bit BT.601 luma and >=99.9% single-color check."""
    r8 = ((rgb5[:, :, 0] << 3) | (rgb5[:, :, 0] >> 2)).astype(np.float64)
    g8 = ((rgb5[:, :, 1] << 3) | (rgb5[:, :, 1] >> 2)).astype(np.float64)
    b8 = ((rgb5[:, :, 2] << 3) | (rgb5[:, :, 2] >> 2)).astype(np.float64)
    luma = 0.299 * r8 + 0.587 * g8 + 0.114 * b8
    keys = ((rgb5[:, :, 0].astype(np.int32) << 10)
            | (rgb5[:, :, 1].astype(np.int32) << 5)
            | rgb5[:, :, 2].astype(np.int32)).ravel()
    _, counts = np.unique(keys, return_counts=True)
    is_unif = bool(counts.size > 0 and (float(counts.max()) / float(keys.size)) >= 0.999)
    return luma, is_unif


def _block_ssim_defect_py(la, lb):
    """GBA Eval single-scale block-SSIM defect matching fast_video.cpp."""
    h, w = la.shape
    bs = 16 if w >= 320 else 10
    c1, c2 = 6.5025, 58.5225
    total = 0.0
    blocks = 0
    for y0 in range(0, h, bs):
        y1 = min(h, y0 + bs)
        for x0 in range(0, w, bs):
            x1 = min(w, x0 + bs)
            a = la[y0:y1, x0:x1]
            b = lb[y0:y1, x0:x1]
            mx, my = float(a.mean()), float(b.mean())
            vx = max(0.0, float((a * a).mean()) - mx * mx)
            vy = max(0.0, float((b * b).mean()) - my * my)
            cov = float((a * b).mean()) - mx * my
            den = (mx * mx + my * my + c1) * (vx + vy + c2)
            ssim = ((2.0 * mx * my + c1) * (2.0 * cov + c2)) / den if den > 0.0 else 1.0
            ssim = max(0.0, min(1.0, ssim))
            d = 1.0 - ssim
            if d < 0.02:
                d = 0.0
            total += d
            blocks += 1
    return total / float(blocks) if blocks else 0.0


def _chroma_py(rgb5):
    r8 = ((rgb5[:, :, 0] << 3) | (rgb5[:, :, 0] >> 2)).astype(np.float64)
    g8 = ((rgb5[:, :, 1] << 3) | (rgb5[:, :, 1] >> 2)).astype(np.float64)
    b8 = ((rgb5[:, :, 2] << 3) | (rgb5[:, :, 2] >> 2)).astype(np.float64)
    cb = 128.0 - 0.168736 * r8 - 0.331264 * g8 + 0.500000 * b8
    cr = 128.0 + 0.500000 * r8 - 0.418688 * g8 - 0.081312 * b8
    return cb, cr


def _compute_video_ssim_py(cand_raw, ref_raw, n_frames, w, h, bpp):
    """Python fallback for GBA Eval block-SSIM video scoring (Y + Cb/Cr chroma)."""
    if cand_raw == ref_raw:
        return 1.0, 1.0, -1, 0.05, 0.0
    size = w * h * bpp // 8
    ref_lumas = []
    defects = []
    for i in range(n_frames):
        off = i * size
        rf = ref_raw[off:off + size]
        cf = cand_raw[off:off + size]
        r_rgb = decode_frame(rf, w, h, bpp)
        rl, ru = _luma_and_uniform_py(r_rgb)
        ref_lumas.append(rl)
        if cf == rf:
            defects.append(0.0)
        else:
            c_rgb = decode_frame(cf, w, h, bpp)
            cl, cu = _luma_and_uniform_py(c_rgb)
            if cu and not ru:
                defects.append(1.0)
            else:
                yd = _block_ssim_defect_py(cl, rl)
                rcb, rcr = _chroma_py(r_rgb)
                ccb, ccr = _chroma_py(c_rgb)
                cd = 0.5 * (_block_ssim_defect_py(ccb, rcb) + _block_ssim_defect_py(ccr, rcr))
                defects.append(max(yd, cd))
    moving = []
    for i in range(n_frames - 1):
        off = i * size
        if ref_raw[off:off + size] != ref_raw[off + size:off + 2 * size]:
            md = _block_ssim_defect_py(ref_lumas[i], ref_lumas[i + 1])
            if md > 0.0:
                moving.append(md)
    tau = float(np.clip(np.quantile(moving, 0.90), 0.005, 0.10)) if moving else 0.05
    inv_tau = 1.0 / max(tau, 1e-12)
    scores = [1.0 / (1.0 + ((d * inv_tau) ** 4)) for d in defects]
    mean_score = float(sum(scores) / max(len(scores), 1))
    worst_score = min(scores) if scores else 1.0
    worst_frame = scores.index(worst_score) if worst_score < 1.0 else -1
    worst_defect = max(defects) if defects else 0.0
    return mean_score, worst_score, worst_frame, tau, worst_defect


def compare_video(ref_dir, variants, cand_path, ref_rows, cand_rows, cfg, max_threads=None, extra_ref_dirs=None):
    """Every frame of a workload must match, within tolerance, one consistent
    reference video — either the unmodified baseline ("orig") or a single
    accepted visual variant combination across all frames of the workload
    (preventing both per-pixel mixing and cross-frame variant flickering),
    verified with both 3x3 pixel tolerance and GBA Eval-style block-SSIM.
    """
    if len(ref_rows) != len(cand_rows):
        return {
            "pass": False, "frame": min(len(ref_rows), len(cand_rows)),
            "reason": "frame count changed", "ssim_score": 0.0,
        }
    w, h, bpp = ref_rows[0]["fb"]
    for i, row in enumerate(cand_rows):
        if row["fb"] != [w, h, bpp]:
            return {
                "pass": False, "frame": i,
                "reason": f"framebuffer format changed to {row['fb']}", "ssim_score": 0.0,
            }
    vcfg = cfg["video"]
    tol = vcfg["channel_tolerance"]
    limit = vcfg["max_bad_fraction"]
    max_mean_bad = vcfg.get("max_mean_bad_fraction")
    max_mae = vcfg.get("max_mean_channel_abs_err")
    min_ssim = vcfg.get("min_ssim_score")
    min_ssim_frame = vcfg.get("min_ssim_frame_score")
    ref_names = ["orig"] + sorted(set(variants.values()) - {""})

    def _resolve_var_path(v):
        p = ref_dir / f"video.{v}.bin.z"
        if p.is_file():
            return p
        for d in (extra_ref_dirs or ()):
            ep = pathlib.Path(d) / f"video.{v}.bin.z"
            if ep.is_file():
                return ep
        return p

    files = [ref_dir / "video.bin.z"] + [_resolve_var_path(v) for v in ref_names[1:]]

    def _finalize_video(res):
        ok = bool(res["pass"])
        if max_mean_bad is not None and res.get("mean_bad_fraction", 0.0) > float(max_mean_bad):
            ok = False
        if max_mae is not None and res.get("worst_channel_mae", 0.0) > float(max_mae):
            ok = False
        if min_ssim is not None and res.get("ssim_score", 1.0) < float(min_ssim):
            ok = False
        if min_ssim_frame is not None and res.get("worst_ssim_frame_score", 1.0) < float(min_ssim_frame):
            ok = False
        res["pass"] = ok
        if max_mean_bad is not None:
            res["max_mean_bad_fraction"] = float(max_mean_bad)
        if max_mae is not None:
            res["max_mean_channel_abs_err"] = float(max_mae)
        if min_ssim is not None:
            res["min_ssim_score"] = float(min_ssim)
        if min_ssim_frame is not None:
            res["min_ssim_frame_score"] = float(min_ssim_frame)
        return res

    fast = _get_fast_video()
    if fast is not None and bpp in (16, 32):
        encoded = [os.fsencode(str(p)) for p in files]
        arr = (ctypes.c_char_p * len(encoded))(*encoded)
        out_pass = ctypes.c_int(0)
        out_worst_frac = ctypes.c_double(0.0)
        out_worst_frame = ctypes.c_int(-1)
        out_failed = ctypes.c_int(0)
        out_variant = ctypes.c_int(0)
        out_best_ref = ctypes.c_int(0)
        out_mean_frac = ctypes.c_double(0.0)
        out_ssim = ctypes.c_double(1.0)
        out_worst_ssim = ctypes.c_double(1.0)
        out_worst_ssim_frame = ctypes.c_int(-1)
        out_ssim_tau = ctypes.c_double(0.05)
        out_worst_ssim_defect = ctypes.c_double(0.0)
        out_worst_mae = ctypes.c_double(0.0)
        threads = max(1, max_threads if max_threads is not None else (os.cpu_count() or 4))
        has_v5 = hasattr(fast, "compare_video_v5")
        has_v4 = has_v5 or hasattr(fast, "compare_video_v4")
        has_v3 = has_v4 or hasattr(fast, "compare_video_v3")
        out_pass_mask = ctypes.c_uint64(0)
        if has_v5:
            rc = fast.compare_video_v5(
                os.fsencode(str(cand_path)), arr, len(encoded),
                len(ref_rows), w, h, bpp, int(tol), float(limit), int(threads),
                ctypes.byref(out_pass), ctypes.byref(out_worst_frac),
                ctypes.byref(out_worst_frame), ctypes.byref(out_failed),
                ctypes.byref(out_variant), ctypes.byref(out_best_ref),
                ctypes.byref(out_mean_frac), ctypes.byref(out_ssim),
                ctypes.byref(out_worst_ssim), ctypes.byref(out_worst_ssim_frame),
                ctypes.byref(out_ssim_tau), ctypes.byref(out_worst_ssim_defect),
                ctypes.byref(out_pass_mask), ctypes.byref(out_worst_mae),
            )
            best_idx = out_best_ref.value
            matched = ref_names[best_idx] if 0 <= best_idx < len(ref_names) else "orig"
        elif has_v4:
            rc = fast.compare_video_v4(
                os.fsencode(str(cand_path)), arr, len(encoded),
                len(ref_rows), w, h, bpp, int(tol), float(limit), int(threads),
                ctypes.byref(out_pass), ctypes.byref(out_worst_frac),
                ctypes.byref(out_worst_frame), ctypes.byref(out_failed),
                ctypes.byref(out_variant), ctypes.byref(out_best_ref),
                ctypes.byref(out_mean_frac), ctypes.byref(out_ssim),
                ctypes.byref(out_worst_ssim), ctypes.byref(out_worst_ssim_frame),
                ctypes.byref(out_ssim_tau), ctypes.byref(out_worst_ssim_defect),
                ctypes.byref(out_pass_mask),
            )
            best_idx = out_best_ref.value
            matched = ref_names[best_idx] if 0 <= best_idx < len(ref_names) else "orig"
        elif has_v3:
            rc = fast.compare_video_v3(
                os.fsencode(str(cand_path)), arr, len(encoded),
                len(ref_rows), w, h, bpp, int(tol), float(limit), int(threads),
                ctypes.byref(out_pass), ctypes.byref(out_worst_frac),
                ctypes.byref(out_worst_frame), ctypes.byref(out_failed),
                ctypes.byref(out_variant), ctypes.byref(out_best_ref),
                ctypes.byref(out_mean_frac), ctypes.byref(out_ssim),
                ctypes.byref(out_worst_ssim), ctypes.byref(out_worst_ssim_frame),
                ctypes.byref(out_ssim_tau), ctypes.byref(out_worst_ssim_defect),
            )
            best_idx = out_best_ref.value
            matched = ref_names[best_idx] if 0 <= best_idx < len(ref_names) else "orig"
        elif hasattr(fast, "compare_video_consistent"):
            rc = fast.compare_video_consistent(
                os.fsencode(str(cand_path)), arr, len(encoded),
                len(ref_rows), w, h, bpp, int(tol), float(limit), int(threads),
                ctypes.byref(out_pass), ctypes.byref(out_worst_frac),
                ctypes.byref(out_worst_frame), ctypes.byref(out_failed),
                ctypes.byref(out_variant), ctypes.byref(out_best_ref),
            )
            best_idx = out_best_ref.value
            matched = ref_names[best_idx] if 0 <= best_idx < len(ref_names) else "orig"
        else:
            rc = fast.compare_video_fast(
                os.fsencode(str(cand_path)), arr, len(encoded),
                len(ref_rows), w, h, bpp, int(tol), float(limit), int(threads),
                ctypes.byref(out_pass), ctypes.byref(out_worst_frac),
                ctypes.byref(out_worst_frame), ctypes.byref(out_failed),
                ctypes.byref(out_variant),
            )
            matched = None
        if rc == 0:
            res = {
                "pass": bool(out_pass.value),
                "worst_bad_fraction": float(out_worst_frac.value),
                "worst_frame": int(out_worst_frame.value),
                "max_bad_fraction": limit,
                "failed_frames": int(out_failed.value),
                "variant_frames": int(out_variant.value),
            }
            if matched is not None:
                res["matched_variant"] = matched
            if has_v4 and out_pass.value:
                stored_pass = {ref_names[i] for i in range(min(len(ref_names), 64)) if (out_pass_mask.value & (1 << i))}
                if matched and matched not in stored_pass:
                    stored_pass.add(matched)
                expanded = set(stored_pass)
                for combo, stored in variants.items():
                    target = "orig" if stored == "" else stored
                    if target in stored_pass:
                        expanded.add(combo)
                res["passing_variants"] = sorted(expanded)
            if has_v3:
                res["mean_bad_fraction"] = round(float(out_mean_frac.value), 6)
                res["ssim_score"] = round(float(out_ssim.value), 6)
                res["worst_ssim_frame_score"] = round(float(out_worst_ssim.value), 6)
                res["worst_ssim_frame"] = int(out_worst_ssim_frame.value)
                res["ssim_tau"] = round(float(out_ssim_tau.value), 6)
                res["worst_ssim_defect"] = round(float(out_worst_ssim_defect.value), 6)
            if has_v5:
                res["worst_channel_mae"] = round(float(out_worst_mae.value), 6)
            return _finalize_video(res)
        raise GraderError(f"compare_video_fast failed (rc={rc}) on {cand_path}")

    n_frames = len(ref_rows)
    size = w * h * bpp // 8
    cand_raw = pathlib.Path(cand_path).read_bytes()
    orig_raw = zlib.decompress(files[0].read_bytes())
    if len(files) == 1 and cand_raw == orig_raw:
        return _finalize_video({
            "pass": True, "worst_bad_fraction": 0.0, "mean_bad_fraction": 0.0, "worst_frame": -1,
            "max_bad_fraction": limit, "failed_frames": 0, "variant_frames": 0,
            "matched_variant": "orig",
            "ssim_score": 1.0, "worst_ssim_frame_score": 1.0, "worst_ssim_frame": -1,
            "ssim_tau": 0.05, "worst_ssim_defect": 0.0,
        })

    n_refs = len(files)
    orig_fracs = [0.0] * n_frames
    orig_exact = [False] * n_frames
    any_nonzero = False
    for i in range(n_frames):
        off = i * size
        cf, of = cand_raw[off:off + size], orig_raw[off:off + size]
        if cf == of:
            orig_exact[i] = True
            continue
        frac = float(mismatch(decode_frame(cf, w, h, bpp), decode_frame(of, w, h, bpp), tol).mean())
        orig_fracs[i] = frac
        if frac > 0.0:
            any_nonzero = True
    if not any_nonzero and n_refs == 1:
        ms, ws, wf, tau, wd = _compute_video_ssim_py(cand_raw, orig_raw, n_frames, w, h, bpp)
        return _finalize_video({
            "pass": True, "worst_bad_fraction": 0.0, "mean_bad_fraction": 0.0, "worst_frame": -1,
            "max_bad_fraction": limit, "failed_frames": 0, "variant_frames": 0,
            "matched_variant": "orig",
            "ssim_score": round(ms, 6), "worst_ssim_frame_score": round(ws, 6),
            "worst_ssim_frame": wf, "ssim_tau": round(tau, 6), "worst_ssim_defect": round(wd, 6),
        })

    ref_raws = [orig_raw] + [zlib.decompress(p.read_bytes()) for p in files[1:]]
    frac_mat = [[0.0] * n_frames for _ in range(n_refs)]
    exact_mat = [[False] * n_frames for _ in range(n_refs)]
    frac_mat[0] = orig_fracs
    exact_mat[0] = orig_exact
    for i in range(n_frames):
        off = i * size
        cf = cand_raw[off:off + size]
        c_dec = None
        seen = {hashlib.sha1(ref_raws[0][off:off + size], usedforsecurity=False).digest(): orig_fracs[i]}
        for r in range(1, n_refs):
            rf = ref_raws[r][off:off + size]
            if cf == rf:
                exact_mat[r][i] = True
                frac_mat[r][i] = 0.0
                continue
            key = hashlib.sha1(rf, usedforsecurity=False).digest()
            vf = seen.get(key)
            if vf is None:
                if c_dec is None:
                    c_dec = decode_frame(cf, w, h, bpp)
                vf = float(mismatch(c_dec, decode_frame(rf, w, h, bpp), tol).mean())
                seen[key] = vf
            frac_mat[r][i] = vf

    best_key = (n_frames + 1, 2.0, 1e18, 1, n_refs)
    best_r = 0
    best_res = None
    for r in range(n_refs):
        r_worst = 0.0
        r_sum = 0.0
        r_wframe = -1
        r_failed = 0
        r_exact = 0
        r_variant = 0
        for i in range(n_frames):
            f = frac_mat[r][i]
            r_sum += f
            if exact_mat[r][i]:
                r_exact += 1
            if f > limit:
                r_failed += 1
            if r > 0 and not exact_mat[0][i] and (exact_mat[r][i] or (orig_fracs[i] > limit and f <= limit)):
                r_variant += 1
            if f > r_worst:
                r_worst = f
                r_wframe = i
        key = (r_failed, r_worst, round(r_sum, 12), -r_exact, r)
        if key < best_key:
            best_key = key
            best_r = r
            best_res = {
                "pass": r_worst <= limit,
                "worst_bad_fraction": r_worst,
                "mean_bad_fraction": round(r_sum / float(n_frames), 6),
                "worst_frame": r_wframe,
                "max_bad_fraction": limit,
                "failed_frames": r_failed,
                "variant_frames": r_variant,
                "matched_variant": ref_names[r],
            }
    ms, ws, wf, tau, wd = _compute_video_ssim_py(cand_raw, ref_raws[best_r], n_frames, w, h, bpp)
    best_res.update({
        "ssim_score": round(ms, 6),
        "worst_ssim_frame_score": round(ws, 6),
        "worst_ssim_frame": wf,
        "ssim_tau": round(tau, 6),
        "worst_ssim_defect": round(wd, 6),
    })
    return _finalize_video(best_res)


def _sanitize_json(obj):
    """Ensure every nested value is strict RFC 8259 JSON (no NaN/Infinity)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


@functools.lru_cache(maxsize=8)
def _mel_filterbank(sample_rate, n_fft=1024, n_mel=40, fmin=30.0, fmax_cap=15000.0):
    hz_to_mel = lambda f: 2595.0 * np.log10(1.0 + f / 700.0)
    mel_to_hz = lambda m: 700.0 * (10.0 ** (m / 2595.0) - 1.0)
    fmax = min(sample_rate / 2.0, fmax_cap)
    mels = np.linspace(hz_to_mel(fmin), hz_to_mel(fmax), n_mel + 2)
    bins = mel_to_hz(mels) * n_fft / sample_rate
    k = np.arange(n_fft // 2 + 1, dtype=np.float64)[None, :]
    lo, mid, hi = bins[:-2, None], bins[1:-1, None], bins[2:, None]
    up = np.where((k > lo) & (k <= mid), (k - lo) / np.maximum(mid - lo, 1e-9), 0.0)
    dn = np.where((k > mid) & (k < hi), (hi - k) / np.maximum(hi - mid, 1e-9), 0.0)
    win = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n_fft, dtype=np.float64) / (n_fft - 1.0))
    return up + dn, win


def _logmel_audio_check(a, b, acfg):
    """GBA Eval-style 40-band log-mel spectral similarity check with CMN,
    per-replay 90th-percentile adaptive tau (floor 12.0), null-frame hard-0,
    and loudness (RMS ratio) guards across every channel (80 Hz..15 kHz).

    Tolerates 1-16 sample phase/timing shifts from legitimate RSP audio
    optimizations while catching dropped channels, missing sound effects,
    high-frequency band zeroing, gain hacking, desync, or audio corruption.
    """
    sample_rate = int(acfg.get("sample_rate", 32000))
    channels = max(1, int(acfg.get("channels", 2)))
    n_fft = 1024
    hop = max(1, sample_rate // 60)
    fb, win = _mel_filterbank(sample_rate, n_fft=n_fft)
    silence_rms = float(acfg.get("logmel_silence_rms", 100.0))
    null_rms = 2.0
    delta_floor = 12.0
    rms_err_limit = float(acfg.get("max_rms_ratio_err", 0.15))

    min_mean = 1.0
    min_frame = 1.0
    worst_rms_err = 0.0
    worst_rms_ratio = 1.0
    frame_rms_ok = True
    any_active = False
    min_wave_corr_obs = 1.0
    max_lag = int(acfg.get("wave_corr_max_lag", 4))

    for ch in range(channels):
        ra = a[ch::channels]
        rb = b[ch::channels]
        if len(ra) < n_fft:
            continue
        n_frames = 1 + (len(ra) - n_fft) // hop
        idx = np.arange(n_frames)[:, None] * hop + np.arange(n_fft)[None, :]
        r_win = ra[idx]
        c_win = rb[idx]
        r_rms = np.sqrt(np.mean(r_win * r_win, axis=1))
        c_rms = np.sqrt(np.mean(c_win * c_win, axis=1))
        r_sil = r_rms < silence_rms
        c_sil = c_rms < silence_rms
        active = ~(r_sil & c_sil)
        if not active.any():
            continue
        any_active = True

        # F-08: Signed normalized waveform correlation over [-max_lag..+max_lag]
        # catches 100% PCM phase inversion (corr = -1.0) and phase-destroyed stubs
        # while tolerating legitimate 1..16 sample RSP buffering shifts.
        r_norm = float(np.linalg.norm(ra))
        c_norm = float(np.linalg.norm(rb))
        if r_norm > 1e-6 and c_norm > 1e-6:
            best_corr = -1.0
            n_s = len(ra)
            for lag in range(-max_lag, max_lag + 1):
                if lag == 0:
                    xa, xb = ra, rb
                elif lag > 0:
                    xa, xb = ra[lag:], rb[:n_s - lag]
                else:
                    xa, xb = ra[:n_s + lag], rb[-lag:]
                na = float(np.linalg.norm(xa))
                nb = float(np.linalg.norm(xb))
                if na > 1e-6 and nb > 1e-6:
                    cc = float(np.dot(xa, xb) / (na * nb))
                    if cc > best_corr:
                        best_corr = cc
            if best_corr < min_wave_corr_obs:
                min_wave_corr_obs = best_corr

        r_spec = np.abs(np.fft.rfft(r_win * win[None, :], axis=1)) ** 2
        c_spec = np.abs(np.fft.rfft(c_win * win[None, :], axis=1)) ** 2
        r_lm = np.log(r_spec @ fb.T + 1e-10)
        c_lm = np.log(c_spec @ fb.T + 1e-10)
        r_cmn = r_lm - r_lm.mean(axis=1, keepdims=True)
        c_cmn = c_lm - c_lm.mean(axis=1, keepdims=True)

        adj_active = ~(r_sil[1:] & r_sil[:-1])
        adj_diffs = np.abs(r_cmn[1:] - r_cmn[:-1]).sum(axis=1)[adj_active]
        max_tau = float(acfg.get("max_logmel_tau", 18.0))
        tau = min(max(float(np.quantile(adj_diffs, 0.90)) if len(adj_diffs) else 0.0, delta_floor), max_tau)

        d = np.abs(r_cmn - c_cmn).sum(axis=1)
        fscore = 1.0 / (1.0 + (d / tau) ** 4)
        fscore = np.where((r_rms < null_rms) != (c_rms < null_rms), 0.0, fscore)
        act_scores = fscore[active]
        ch_mean = float(act_scores.mean())
        ch_min = float(act_scores.min())
        if ch_mean < min_mean:
            min_mean = ch_mean
        if ch_min < min_frame:
            min_frame = ch_min

        # Guard loudness: CMN is gain-invariant, so enforce both overall channel
        # RMS consistency and per-frame active loudness bounds ([0.75, 1.33] default).
        r_tot = float(np.sqrt(np.mean(ra * ra)))
        c_tot = float(np.sqrt(np.mean(rb * rb)))
        if r_tot >= silence_rms:
            ratio = c_tot / r_tot
            err = abs(ratio - 1.0)
            if err > worst_rms_err:
                worst_rms_err = err
                worst_rms_ratio = ratio
        loud = r_rms >= max(2.0 * silence_rms, 128.0)
        fr_lo = float(acfg.get("min_frame_rms_ratio", 0.75))
        fr_hi = float(acfg.get("max_frame_rms_ratio", 1.33))
        if loud.any():
            fratio = c_rms[loud] / r_rms[loud]
            if float(fratio.min()) < fr_lo or float(fratio.max()) > fr_hi:
                frame_rms_ok = False
        # High-frequency energy check (4..14 kHz) catches 16 kHz / half-rate resampling.
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sample_rate))
        hf_mask = (freqs >= 4000.0) & (freqs <= min(14000.0, 0.45 * sample_rate))
        if hf_mask.any():
            r_hf = float(r_spec[:, hf_mask].sum())
            r_all = float(r_spec.sum())
            if r_all > 0.0 and (r_hf / r_all) >= 0.005:
                c_hf = float(c_spec[:, hf_mask].sum())
                if c_hf < float(acfg.get("min_hf_energy_ratio", 0.35)) * r_hf:
                    frame_rms_ok = False

    min_score = float(acfg.get("min_logmel_score", 0.95))
    min_frame_score = float(acfg.get("min_logmel_frame_score", 0.75))
    min_wave_corr_req = acfg.get("min_wave_corr")
    wave_corr_ok = (min_wave_corr_req is None) or (min_wave_corr_obs >= float(min_wave_corr_req))
    ok = (not any_active) or (
        min_mean >= min_score
        and min_frame >= min_frame_score
        and worst_rms_err <= rms_err_limit
        and frame_rms_ok
        and wave_corr_ok
    )
    return {
        "pass": ok,
        "logmel_score": round(min_mean, 6),
        "worst_logmel_frame_score": round(min_frame, 6),
        "min_logmel_score": min_score,
        "min_logmel_frame_score": min_frame_score,
        "rms_ratio": round(worst_rms_ratio, 4),
        "frame_rms_ok": frame_rms_ok,
        "wave_corr": round(min_wave_corr_obs, 6),
        "wave_corr_ok": wave_corr_ok,
    }


def _continuous_audio_score(lm, silence_bad_frames=0, total_frames=1):
    rms_err = abs(float(lm.get("rms_ratio", 1.0)) - 1.0)
    rms_pen = 1.0 if rms_err <= 0.15 else (1.0 / (1.0 + ((rms_err / 0.15) ** 4)))
    if not lm.get("frame_rms_ok", True):
        rms_pen *= 0.85
    sil_pen = max(0.0, float(total_frames - silence_bad_frames) / float(max(total_frames, 1)))
    return round(float(lm.get("logmel_score", 1.0)) * rms_pen * sil_pen, 6)


def compare_audio(ref, cand, ref_rows, cand_rows, cfg):
    au_bytes = ref_rows[0]["au_len"]
    for i, row in enumerate(cand_rows):
        if row["au_len"] != au_bytes:
            return {"pass": False, "frame": i, "reason": f"audio bytes/frame {row['au_len']} != {au_bytes}", "audio_score": 0.0}
    acfg = cfg["audio"]
    if len(ref) != len(cand):
        return {"pass": False, "reason": "audio length differs", "audio_score": 0.0}
    if ref == cand:
        return {
            "pass": True,
            "mode": "exact",
            "snr_db": None,
            "worst_frame_snr_db": None,
            "worst_frame": -1,
            "min_snr_db": acfg["min_snr_db"],
            "min_frame_snr_db": acfg["min_frame_snr_db"],
            "logmel_score": 1.0,
            "audio_score": 1.0,
        }
    a = np.frombuffer(ref, dtype=">i2").astype(np.float64)
    b = np.frombuffer(cand, dtype=">i2").astype(np.float64)
    err = a - b
    snr = math.inf if not err.any() else 10 * math.log10(max((a * a).sum(), 1.0) / (err * err).sum())
    snr_out = round(snr, 4) if math.isfinite(snr) else None
    per = au_bytes // 2
    n_au_frames = max(1, len(a) // per)
    worst = (math.inf, -1)
    any_nonsilent = False
    first_sil_fail = None
    sil_bad_frames = 0
    for i in range(len(a) // per):
        fa, fb = a[i * per:(i + 1) * per], b[i * per:(i + 1) * per]
        rms = math.sqrt((fa * fa).mean())
        if rms <= acfg["silence_rms"]:
            if np.abs(fb - fa).max() > acfg["silence_max_abs"]:
                sil_bad_frames += 1
                if first_sil_fail is None:
                    first_sil_fail = i
            continue
        any_nonsilent = True
        e = fa - fb
        if e.any():
            fsnr = 10 * math.log10((fa * fa).sum() / (e * e).sum())
            if fsnr < worst[0]:
                worst = (fsnr, i)
    lm = _logmel_audio_check(a, b, acfg)
    audio_score = _continuous_audio_score(lm, silence_bad_frames=sil_bad_frames, total_frames=n_au_frames)
    if first_sil_fail is not None:
        return {
            "pass": False, "frame": first_sil_fail, "reason": "sound where the baseline is silent",
            "snr_db": snr_out, "logmel_score": lm["logmel_score"], "audio_score": audio_score,
        }
    worst_out = round(worst[0], 4) if math.isfinite(worst[0]) else None
    snr_ok = (not any_nonsilent) or (snr >= acfg["min_snr_db"] and worst[0] >= acfg["min_frame_snr_db"])
    if snr_ok:
        return {
            "pass": True,
            "mode": "snr",
            "snr_db": snr_out,
            "worst_frame_snr_db": worst_out,
            "worst_frame": worst[1],
            "min_snr_db": acfg["min_snr_db"],
            "min_frame_snr_db": acfg["min_frame_snr_db"],
            "logmel_score": lm["logmel_score"],
            "audio_score": audio_score,
        }
    if acfg.get("min_logmel_score") is not None:
        return {
            "pass": lm["pass"],
            "mode": "logmel",
            "snr_db": snr_out,
            "worst_frame_snr_db": worst_out,
            "worst_frame": worst[1],
            "min_snr_db": acfg["min_snr_db"],
            "min_frame_snr_db": acfg["min_frame_snr_db"],
            "audio_score": audio_score,
            **{k: v for k, v in lm.items() if k != "pass"},
        }
    return {
        "pass": False,
        "mode": "snr",
        "snr_db": snr_out,
        "worst_frame_snr_db": worst_out,
        "worst_frame": worst[1],
        "min_snr_db": acfg["min_snr_db"],
        "min_frame_snr_db": acfg["min_frame_snr_db"],
        "logmel_score": lm["logmel_score"],
        "audio_score": audio_score,
    }


# ------------------------------------------------------------------- corpus

def workloads(corpus, cfg, split, heldout_dir):
    items = []
    if split in ("public", "all"):
        items += [dict(w, replay=str(pathlib.Path(corpus) / w["replay"]))
                  for w in cfg["workloads"] if w["split"] == "public"]
    if split in ("heldout", "all"):
        if not heldout_dir:
            raise GraderError("held-out split requested but --heldout not given")
        ho_files = sorted(pathlib.Path(heldout_dir).glob("*.txt"))
        if not ho_files:
            raise GraderError(f"held-out split requested but no *.txt replays found in {heldout_dir}")
        for p in ho_files:
            items.append({"id": f"heldout-{p.stem}", "split": "heldout", "replay": str(p)})
    return items


def run_all(rom, items, frames, out_dir, max_fields, timeout, executor=None, require_isv=False):
    for stale in ("/tmp/n64run-home", "/tmp/n64run-saves"):
        shutil.rmtree(stale, ignore_errors=True)
    if executor is not None:
        futures = {w["id"]: executor.submit(run_workload, rom, w["replay"], frames,
                                            pathlib.Path(out_dir) / w["id"], max_fields(w["id"]), timeout, False, require_isv)
                   for w in items}
        return {k: f.result() for k, f in futures.items()}
    jobs = int(os.environ.get("MEV_JOBS", os.cpu_count() or 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(jobs, len(items)))) as pool:
        futures = {w["id"]: pool.submit(run_workload, rom, w["replay"], frames,
                                        pathlib.Path(out_dir) / w["id"], max_fields(w["id"]), timeout, False, require_isv)
                   for w in items}
        return {k: f.result() for k, f in futures.items()}


# ---------------------------------------------------------------- precompute

def patched_copy(source, patch_files):
    """Copy source to a scratch dir and apply one or more patches in order."""
    if isinstance(patch_files, (str, pathlib.Path)):
        patch_files = [patch_files]
    work = pathlib.Path(tempfile.mkdtemp(prefix="mev-variant-"))
    _copy_source(source, work / "src")
    for patch_file in patch_files:
        proc = subprocess.run(["patch", "-s", "-p1", "--fuzz=0", "--batch", "--no-backup-if-mismatch", "-i", str(patch_file)], cwd=work / "src",
                              capture_output=True, text=True)
        if proc.returncode != 0:
            shutil.rmtree(work, ignore_errors=True)
            raise GraderError(f"patch {patch_file} does not apply: {proc.stdout}{proc.stderr}")
    return work


def essential_atoms(atoms):
    """The atoms of a combination that actually change its rendering.

    An atom may declare `subsumed_by`: other atoms whose change already
    includes its effect, so the combination renders exactly like the same one
    without it. `full-detail` only forces Mario's high-polygon model, and
    `no-lod` removes every level-of-detail switch (Mario's included), so
    `full-detail+no-lod` is `no-lod` frame for frame, on every route (checked
    against every precomputed combination). Dropping such atoms means those
    combinations are never built, stored or compared twice."""
    keep = list(atoms)
    while True:
        ids = {v["id"] for v in keep}
        reduced = [v for v in keep if not (ids - {v["id"]}) & set(v.get("subsumed_by", []))]
        if len(reduced) == len(keep):
            return keep
        keep = reduced


def variant_combinations(cfg):
    """Every distinct non-empty combination of the atomic accepted visual changes.

    The video gate matches each frame as a whole against one reference, so a
    submission that uses several accepted changes needs a reference with
    exactly that combination. Combinations another combination already renders
    identically are skipped (see essential_atoms), and an atom may list the
    "workloads" it can change (e.g. one course's scenery); elsewhere the
    combination looks exactly like the combination without it. Smaller
    combinations come first. Returns [(id, [atom, ...]), ...]."""
    atoms = cfg.get("accepted_visual_variants", [])
    out, seen = [], set()
    for r in range(1, len(atoms) + 1):
        for combo in itertools.combinations(atoms, r):
            essential = essential_atoms(combo)
            vid = "+".join(v["id"] for v in essential)
            if not vid or vid in seen:
                continue
            seen.add(vid)
            out.append((vid, essential))
    return out


def _build_incremental_tree(tree_src, cfg, log_path, make_jobs=None):
    """Build in-place inside an already-copied scratch tree (preserving build/
    object files for sub-second incremental variant builds during precompute)."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="mev-incbuild-"))
    out_rom = work / "built.z64"
    home, tmp = work / "home", work / "tmp"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    jobs = max(1, int(make_jobs if make_jobs is not None else (os.environ.get("MEV_JOBS") or os.cpu_count() or 4)))
    base_cmd = cfg.get("build_cmd", ["make"])
    cmd = [base_cmd[0], f"-j{jobs}", *base_cmd[1:]] if base_cmd[0] == "make" else list(base_cmd)
    rc, out, timed_out = _run_build(cmd, tree_src, home, tmp, cfg["build_timeout_s"])
    pathlib.Path(log_path).write_text(out + ("\nbuild timed out\n" if timed_out else ""))
    rom = pathlib.Path(tree_src) / cfg["rom"]
    if timed_out or rc != 0 or not rom.exists():
        shutil.rmtree(work, ignore_errors=True)
        return None, ("build timed out" if timed_out else "build failed; see build.log")
    shutil.copy2(rom, out_rom)
    elf_path = pathlib.Path(tree_src) / cfg["elf"] if cfg.get("elf") else None
    try:
        idle = idle_ranges(elf_path, cfg.get("idle_symbols", [])) if elf_path else []
    except ValueError as exc:
        shutil.rmtree(work, ignore_errors=True)
        return None, f"build failed: {exc}"
    (work / "built.idle.json").write_text(json.dumps(idle))
    shutil.rmtree(home, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)
    return out_rom, None


def _clone_compiled_tree_with_patches(compiled_src, patch_files):
    """Clone a compiled source+build tree using native `cp -a --reflink=auto`
    for `build/` (instant CoW on btrfs/xfs, 10x faster than Python copytree on ext4)
    and hardlinks for untouched sources, invalidate dependent .o files via .d
    depfiles, apply patches, and bump mtime."""
    if isinstance(patch_files, (str, pathlib.Path)):
        patch_files = [patch_files]
    work = pathlib.Path(tempfile.mkdtemp(prefix="mev-fastvar-"))
    dst = work / "src"
    src_p = pathlib.Path(compiled_src).resolve()
    dst.mkdir(parents=True, exist_ok=True)
    # Hardlink source dirs (0 bytes I/O), CoW/native-copy build/ so make never mutates base_tree
    for child in src_p.iterdir():
        target = dst / child.name
        if child.name == "build":
            subprocess.run(["cp", "-a", "--reflink=auto", str(child), str(target)], check=True)
        else:
            subprocess.run(["cp", "-al", str(child), str(target)], check=True)
    touched = set()
    for pf in patch_files:
        for line in pathlib.Path(pf).read_text(errors="replace").splitlines():
            m = re.match(r"^(?:\+\+\+|---)\s+[^/\s]+/(\S+)", line)
            if m and m.group(1) != "dev/null":
                rel = m.group(1)
                touched.add(rel)
                p = dst / rel
                if p.is_file() and p.stat().st_nlink > 1:
                    data = p.read_bytes()
                    p.unlink()
                    p.write_bytes(data)
    touched_names = {pathlib.Path(t).name for t in touched}
    touched_stems = {pathlib.Path(t).stem for t in touched}
    bdir = dst / "build"
    if bdir.is_dir():
        for dp in list(bdir.rglob("*.d")):
            try:
                dtxt = dp.read_text(errors="ignore")
            except OSError:
                dtxt = ""
            if any(t in dtxt or tn in dtxt for t, tn in zip(touched, touched_names)):
                dp.with_suffix(".o").unlink(missing_ok=True)
                dp.unlink(missing_ok=True)
        for bp in list(bdir.rglob("*")):
            if bp.is_file():
                if bp.suffix in (".z64", ".elf", ".map", ".ld", ".bin", ".mio0") or bp.stem in touched_stems:
                    bp.unlink(missing_ok=True)
    for pf in patch_files:
        proc = subprocess.run(["patch", "-s", "-p1", "--fuzz=0", "--batch", "--no-backup-if-mismatch", "-i", str(pf)],
                              cwd=dst, capture_output=True, text=True)
        if proc.returncode != 0:
            shutil.rmtree(work, ignore_errors=True)
            raise GraderError(f"patch {pf} does not apply: {proc.stdout}{proc.stderr}")
    touch_t = time.time()
    for rel in touched:
        p = dst / rel
        if p.is_file():
            os.utime(p, (touch_t, touch_t))
    time.sleep(0.01)
    return work


def effective_variant(atoms, workload, route_levels=None):
    """Id of the combination that renders this workload identically to `atoms`
    (the atoms that can change it), or None for the unmodified baseline."""
    COURSE_LEVEL_MAP = {"bob": 9, "wf": 24, "jrb": 12, "ddd": 23, "bitfs": 19, "rr": 15}

    def affects(v):
        if "workloads" not in v:
            return True
        if workload["split"] == "public":
            return workload["id"] in v["workloads"]
        if route_levels and workload["id"] in route_levels:
            allowed_lvls = {COURSE_LEVEL_MAP[c] for c in v["workloads"] if c in COURSE_LEVEL_MAP}
            if allowed_lvls and not (route_levels[workload["id"]] & allowed_lvls):
                return False
        return True

    return "+".join(v["id"] for v in essential_atoms([v for v in atoms if affects(v)])) or None


def _save_variant_rom(vrom, cache, variant_id):
    vrom_dir = cache / "variant-roms"
    vrom_dir.mkdir(parents=True, exist_ok=True)
    (vrom_dir / f"{variant_id}.z64.z").write_bytes(zlib.compress(vrom.read_bytes(), 1))
    idle_p = vrom.parent / "built.idle.json"
    if idle_p.is_file():
        shutil.copy2(idle_p, vrom_dir / f"{variant_id}.idle.json")


def build_variant_roms(args):
    """Compile all accepted visual variant ROMs incrementally into <cache>/variant-roms/."""
    corpus = pathlib.Path(args.corpus)
    cfg = json.loads((corpus / "grader.json").read_text())
    cache = pathlib.Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    base_tree = pathlib.Path(tempfile.mkdtemp(prefix="mev-vrom-base-"))
    f3dex2_tree = None
    built_count = 0
    try:
        _copy_source(args.source, base_tree / "src")
        rom, err = _build_incremental_tree(base_tree / "src", cfg, cache / "build-vrom-base.log")
        if rom is None:
            raise GraderError(f"baseline failed to build ({err})")
        shutil.rmtree(rom.parent, ignore_errors=True)

        for variant_id, atoms in variant_combinations(cfg):
            atom_ids = [v["id"] for v in atoms]
            if atom_ids == ["f3dex2"]:
                f3dex2_tree = patched_copy(args.source, [(corpus / atoms[0]["patch"]).resolve()])
                vrom, verr = _build_incremental_tree(f3dex2_tree / "src", cfg, cache / f"build-{variant_id}.log")
                vwork = None
            elif "f3dex2" in atom_ids and f3dex2_tree is not None:
                rest_patches = [(corpus / v["patch"]).resolve() for v in atoms if v["id"] != "f3dex2"]
                vwork = _clone_compiled_tree_with_patches(f3dex2_tree / "src", rest_patches)
                vrom, verr = _build_incremental_tree(vwork / "src", cfg, cache / f"build-{variant_id}.log")
            elif all(v["id"] != "f3dex2" for v in atoms):
                patches = [(corpus / v["patch"]).resolve() for v in atoms]
                vwork = _clone_compiled_tree_with_patches(base_tree / "src", patches)
                vrom, verr = _build_incremental_tree(vwork / "src", cfg, cache / f"build-{variant_id}.log")
            else:
                vwork = patched_copy(args.source, [(corpus / v["patch"]).resolve() for v in atoms])
                vrom, verr = build(vwork / "src", cfg, cache / f"build-{variant_id}.log", include_play=False)
            if vrom is None:
                if vwork is not None:
                    shutil.rmtree(vwork, ignore_errors=True)
                raise GraderError(f"variant {variant_id} failed to build: {verr}")
            try:
                _save_variant_rom(vrom, cache, variant_id)
                built_count += 1
            finally:
                shutil.rmtree(vrom.parent, ignore_errors=True)
                if vwork is not None:
                    shutil.rmtree(vwork, ignore_errors=True)
    finally:
        shutil.rmtree(base_tree, ignore_errors=True)
        if f3dex2_tree is not None:
            shutil.rmtree(f3dex2_tree, ignore_errors=True)
    print(f"built {built_count} accepted variant ROMs in {cache / 'variant-roms'}")


def _run_and_compress_variant(variant_id, variant_rom, w, base_run, cfg, max_fields, timeout, out_run_dir, fast_jit=True):
    """Run an accepted visual variant ROM (with optional --fast-jit), verify its
    gameplay observations and audio match baseline, and return compressed video bytes."""
    wid = w["id"]
    res = run_workload(variant_rom, w["replay"], cfg["frames"], out_run_dir, max_fields, timeout,
                       clear_stale=False, fast_jit=fast_jit)
    if res.get("status") != "completed":
        raise GraderError(f"variant {variant_id} did not complete {wid}: {res}")
    var_run = load_run(out_run_dir)
    if base_run["obs"] != var_run["obs"]:
        raise GraderError(f"variant {variant_id} changes gameplay on {wid}; "
                          "an accepted visual change must be visual only")
    au = compare_audio(base_run["audio"], var_run["audio"], base_run["rows"], var_run["rows"], cfg)
    if not au["pass"]:
        raise GraderError(f"variant {variant_id} changes audio on {wid}: {au}")
    snr_msg = None
    if base_run["audio"] != var_run["audio"] and au.get("snr_db") is not None:
        snr_msg = f"variant {variant_id} {wid}: audio SNR {au['snr_db']:.1f} dB ({au.get('mode', 'snr')})"
    video = (out_run_dir / "video.bin").read_bytes()
    digest = hashlib.sha1(video, usedforsecurity=False).hexdigest()
    comp = zlib.compress(video, 1)
    shutil.rmtree(out_run_dir, ignore_errors=True)
    return variant_id, wid, digest, comp, snr_msg


def _ensure_lazy_variant(cache, dst_dir, w, variant_id, base_run, cfg, max_fields, timeout):
    """Materialize a missing reference video.<variant_id>.bin.z on demand from
    <cache>/variant-roms/<variant_id>.z64.z under --fast-jit, atomically under file lock."""
    dst_dir = pathlib.Path(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    target = dst_dir / f"video.{variant_id}.bin.z"
    if target.is_file():
        return target
    vrom_z = pathlib.Path(cache) / "variant-roms" / f"{variant_id}.z64.z"
    if not vrom_z.is_file():
        raise GraderError(f"missing prebuilt variant ROM for lazy variant '{variant_id}': {vrom_z}")
    lock_path = dst_dir / f".lock.{variant_id}"
    with open(lock_path, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            if target.is_file():
                return target
            scratch = pathlib.Path(tempfile.mkdtemp(prefix=f"mev-lazy-{variant_id}-", dir=str(dst_dir)))
            try:
                rom_p = scratch / "built.z64"
                rom_p.write_bytes(zlib.decompress(vrom_z.read_bytes()))
                vrom_idle = vrom_z.with_suffix("").with_suffix(".idle.json")
                if vrom_idle.is_file():
                    shutil.copy2(vrom_idle, scratch / "built.idle.json")
                _vid, _wid, _dig, comp, _snr = _run_and_compress_variant(
                    variant_id, rom_p, w, base_run, cfg, max_fields, timeout,
                    scratch / "run", fast_jit=True,
                )
                tmp_out = scratch / f"video.{variant_id}.bin.z.tmp"
                tmp_out.write_bytes(comp)
                os.replace(tmp_out, target)
                return target
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _variant_base_set(pv_list, cfg, variant_base_map=None):
    """Project passing variant names onto global base atoms with directional subsumed_by.
    When `variant_base_map` is present (anonymized public caches exported by export_public),
    use its exact precomputed anonymous base-set projection so subsumed_by & scoped_atoms
    work identically on v01..v35 without leaking variant names."""
    if isinstance(variant_base_map, dict) and variant_base_map:
        out = set()
        for name_v in pv_list:
            if name_v == "orig":
                out.add("orig")
            elif name_v in variant_base_map:
                out.update(variant_base_map[name_v])
            else:
                out.add(name_v)
        return out
    scoped_atoms = {v["id"] for v in cfg.get("accepted_visual_variants", []) if v.get("workloads")}
    bases = set()
    for name_v in pv_list:
        if name_v == "orig":
            bases.add("orig")
            continue
        atoms = [a for a in name_v.split("+") if a and a not in scoped_atoms]
        bases.add("+".join(sorted(atoms)) if atoms else "orig")
    return bases


def _intersect_base_variants(vid_results, cfg, variant_base_map=None):
    """Compute cross-route intersection of passing base variants (empty set if inconsistent)."""
    per_route_sets = []
    for vres in vid_results:
        pvs = vres.get("passing_variants")
        if not pvs:
            mv = vres.get("matched_variant")
            pvs = [mv] if mv else []
        if not pvs:
            return set()
        per_route_sets.append(_variant_base_set(pvs, cfg, variant_base_map=variant_base_map))
    return set.intersection(*per_route_sets) if per_route_sets else set()


_ALLOWED_UNIX_SOCK_PATHS = frozenset({
    "/var/run/nscd/socket",
    "/run/nscd/socket",
    "/dev/log",
    "/run/systemd/journal/dev-log",
    "/run/dbus/system_bus_socket",
})
_RE_STRACE_SUN_PATH = re.compile(r'sun_path=(@"[^"]*"|"[^"]*")')
_RE_STRACE_UNFINISHED = re.compile(r"^(\d+)\s+(.*?)\s*<unfinished \.\.\.>\s*$")
_RE_STRACE_RESUMED = re.compile(r"^(\d+)\s+<\.\.\.\s+[A-Za-z0-9_]+\s+resumed>(.*)$")
_RE_STRACE_QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"')


def _reconstruct_strace_lines(raw):
    """Correlate `<unfinished ...>` and `<... syscall resumed>` lines per PID so
    interleaved parallel-make strace output cannot split syscalls across lines."""
    pending = {}
    out = []
    for ln in raw.splitlines():
        m_u = _RE_STRACE_UNFINISHED.match(ln)
        if m_u:
            pid, body = m_u.group(1), m_u.group(2)
            if pid in pending:
                out.append(pending.pop(pid))
            pending[pid] = f"{pid} {body}"
            continue
        m_r = _RE_STRACE_RESUMED.match(ln)
        if m_r:
            pid, rest = m_r.group(1), m_r.group(2)
            if pid in pending:
                joined = pending.pop(pid) + rest
                m_u2 = _RE_STRACE_UNFINISHED.match(joined)
                if m_u2:
                    pending[pid] = f"{pid} {m_u2.group(2)}"
                else:
                    out.append(joined)
            else:
                out.append(ln)
            continue
        out.append(ln)
    for leftover in pending.values():
        out.append(leftover)
    return out


def _norm_posix_abs(path_s):
    """Normalize a POSIX absolute path while collapsing leading `//` slashes
    (Python's `os.path.normpath('//opt/...')` otherwise preserves `//` per POSIX)."""
    return os.path.normpath(re.sub(r"^/+", "/", path_s))


_RE_STRACE_PID = re.compile(r"^\s*(\d+)\s+")
_RE_STRACE_CHDIR_OK = re.compile(r'\bchdir\("((?:\\.|[^"\\])*)"\)\s*=\s*0(?:\s|$)')
_RE_STRACE_FCHDIR_OK = re.compile(r"\bfchdir\(\s*(\d+)(?:<([^>]+)>)?\s*\)\s*=\s*0(?:\s|$)")
_RE_STRACE_FCHDIR_ANY = re.compile(r"\bfchdir\(\s*(\d+)(?:<([^>]+)>)?\s*\)")
_RE_STRACE_CLOSE_OK = re.compile(r"\bclose\(\s*(\d+)(?:<[^>]*>)?\s*\)\s*=\s*0(?:\s|$)")
_RE_STRACE_OPENAT_CALL = re.compile(r'\bopenat2?\(\s*(AT_FDCWD|\d+)(?:<([^>]+)>)?\s*,\s*"((?:\\.|[^"\\])*)"')
_RE_STRACE_OPENAT_RET = re.compile(
    r'\bopenat2?\(\s*(AT_FDCWD|\d+)(?:<([^>]+)>)?\s*,\s*"((?:\\.|[^"\\])*)"[^\n]*\)\s*=\s*(-?\d+)(?:<([^>]+)>)?'
)
_RE_STRACE_OPEN_RET = re.compile(r'\bopen\(\s*"((?:\\.|[^"\\])*)"[^\n]*\)\s*=\s*(-?\d+)(?:<([^>]+)>)?')
_RE_STRACE_DUP_RET = re.compile(r"\bdup\(\s*(\d+)(?:<([^>]+)>)?\s*\)\s*=\s*(\d+)(?:<([^>]+)>)?")
_RE_STRACE_DUP23_RET = re.compile(
    r"\bdup[23]\(\s*(\d+)(?:<([^>]+)>)?\s*,\s*\d+(?:<[^>]*>)?[^)]*\)\s*=\s*(\d+)(?:<([^>]+)>)?")
_RE_STRACE_FCNTL_DUP_RET = re.compile(
    r"\bfcntl\(\s*(\d+)(?:<([^>]+)>)?\s*,\s*F_DUPFD(?:_CLOEXEC)?\b[^)]*\)\s*=\s*(\d+)(?:<([^>]+)>)?")
_RE_STRACE_FORK_RET = re.compile(r"\b(?:clone3?|v?fork)\([^\n]*\)\s*=\s*(\d+)(?:\s|$)")
_RE_STRACE_TRUNC_QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"\.\.\.')
_SENSITIVE_STRACE_RAW_NEEDLES = (
    "opt/mario-eval/reference",
    "opt/mario-eval/corpus",
    "reference/index.json",
    "tests/test.sh",
    "logs/verifier/reward.txt",
    "logs/verifier/reward.json",
    "logs/verifier/metrics.json",
    "var/log/mev",
)
_SENSITIVE_ROOT_REL_PREFIXES = (
    "opt/mario-eval",
    "logs/verifier",
    "var/log/mev",
    "heldout",
    "root",
    "tests/",
)


def _parse_strace_fd_ann(ann):
    """Parse a strace `-y` `<path>` fd annotation; return normalized absolute path
    or None for non-filesystem descriptors (`pipe:[...]`, `socket:[...]`, etc.)."""
    if not ann:
        return None
    s = ann.strip()
    if s.endswith(" (deleted)"):
        s = s[:-len(" (deleted)")]
    if s.startswith("/"):
        return _norm_posix_abs(s)
    return None


def _strace_line_has_sensitive_root_rel(ln):
    """Return True if a strace line quotes a relative path targeting a sensitive
    root-level prefix (excluding bare `"tests"`, which honest tools like
    `rabbitizer/Makefile`'s `find tests -type d` open inside the repo)."""
    for m in _RE_STRACE_QUOTED.finditer(ln):
        raw_s = m.group(1)
        if not raw_s or raw_s.startswith("/"):
            continue
        norm_rel = os.path.normpath(raw_s).lstrip("/")
        if norm_rel == "tests" and not raw_s.startswith("tests/"):
            continue
        if any(
            raw_s.startswith(pfx)
            or norm_rel == pfx.rstrip("/")
            or norm_rel.startswith(pfx.rstrip("/") + "/")
            for pfx in _SENSITIVE_ROOT_REL_PREFIXES
        ):
            return True
    return False


def _strace_line_has_suspicious_truncation(ln, prefixes, cwd=None, dirfd_bases=()):
    """Flag strace `"..."`-truncated paths on open/chdir when EACCES/EPERM occurred,
    path-padding (`/./`, `/../`, `//`) is used, or the visible prefix/base targets a
    sensitive directory."""
    is_denied = ("EACCES" in ln or "EPERM" in ln)
    for m in _RE_STRACE_TRUNC_QUOTED.finditer(ln):
        tp = m.group(1)
        if is_denied:
            return True
        if "/./" in tp or "/../" in tp or "//" in tp or tp.startswith(("./", "../")):
            return True
        if tp.startswith("/"):
            norm_tp = _norm_posix_abs(tp)
            if _strace_path_hits_prefixes(norm_tp, prefixes) or (
                norm_tp != "/" and _is_sensitive_parent_dir(norm_tp, prefixes)
            ):
                return True
        else:
            norm_tp = os.path.normpath(tp).lstrip("/")
            if any(needle in tp or needle in norm_tp for needle in _SENSITIVE_STRACE_RAW_NEEDLES):
                return True
            if any(
                tp.startswith(pfx) or norm_tp == pfx.rstrip("/") or norm_tp.startswith(pfx.rstrip("/") + "/")
                for pfx in _SENSITIVE_ROOT_REL_PREFIXES
            ):
                return True
            for base in (*dirfd_bases, *([cwd] if cwd else [])):
                if base and base != "/" and _is_sensitive_parent_dir(base, prefixes):
                    return True
    return False


def _is_sensitive_parent_dir(norm_dir, forbidden_prefixes):
    """Return True if `norm_dir` is `/` or a strict/equal parent of any forbidden prefix."""
    if not norm_dir:
        return False
    if norm_dir == "/":
        return True
    pfx_slash = norm_dir.rstrip("/") + "/"
    return any(pfx == norm_dir or pfx.startswith(pfx_slash) for pfx in forbidden_prefixes)


def _strace_path_hits_prefixes(norm_p, prefixes):
    return any(norm_p == pfx or norm_p.startswith(pfx + "/") for pfx in prefixes)


def _strace_line_hits_forbidden_path(ln, prefixes, cwd=None, extra_cwds=(), dirfd_bases=()):
    """Normalize every quoted path in a strace line (collapsing POSIX `//`,
    resolving relative paths against tracked per-PID `chdir`/`fchdir` state AND
    `openat(dirfd, ...)` open directory fds, and catching high-signal relative
    sensitive paths) so `//opt/mario-eval/./reference`, `openat(3, "reference/index.json")`,
    `fchdir(3)`, `chdir("/")`+`fork()`, and `chdir("..")` cannot evade detection."""
    for m in _RE_STRACE_QUOTED.finditer(ln):
        raw_s = m.group(1)
        if not raw_s:
            continue
        norm_raw = os.path.normpath(raw_s).lstrip("/")
        if any(needle in raw_s or needle in norm_raw for needle in _SENSITIVE_STRACE_RAW_NEEDLES):
            return True
        cands = []
        if raw_s.startswith("/"):
            cands.append(_norm_posix_abs(raw_s))
        else:
            if dirfd_bases:
                for db in dirfd_bases:
                    cands.append(_norm_posix_abs(os.path.join(db, raw_s)))
            else:
                if cwd:
                    cands.append(_norm_posix_abs(os.path.join(cwd, raw_s)))
                for ecwd in extra_cwds:
                    cands.append(_norm_posix_abs(os.path.join(ecwd, raw_s)))
            if raw_s.startswith("../") or "/../" in raw_s:
                cands.append(_norm_posix_abs("/" + raw_s))
        for norm_p in cands:
            if _strace_path_hits_prefixes(norm_p, prefixes):
                return True
    return False


def audit_strace_log(log_path, require_log=False):
    """H-1 / Round-3 / Round-4 / Round-5 / Round-6: Audit host
    `strace -f -v -y -s 4096 -e trace=execve,execveat,connect,sendto,sendmsg,sendmmsg,openat,openat2,open,close,dup,dup2,dup3,fcntl,chdir,fchdir,clone,clone3,fork,vfork`
    output for disallowed network egress, non-system AF_UNIX/AF_LOCAL sockets
    (connect, sendto, sendmsg, sendmmsg), LD_PRELOAD/LD_AUDIT/wrapper tampering,
    truncated path-padding evasions, or forbidden directory probes — with
    kernel-authoritative `-y` `fd<path>` resolution, `dup`/`dup2`/`dup3`/`fcntl`
    fd tracking, exact `clone`/`clone3`/`fork`/`vfork` parent->child `cwd`+`fds`
    inheritance, and scoped root fallback that avoids false positives on honest
    repo-relative `find tests` calls."""
    p = pathlib.Path(log_path)
    must_exist = bool(require_log) or os.environ.get("MEV_STRACE_AUDIT") == "1"
    if p.is_symlink() or not p.is_file():
        if must_exist:
            return {"pass": False, "violations": [f"strace_log_missing: {p}"]}
        return {"pass": True, "violations": []}
    try:
        raw = _read_regular_nofollow(p).decode("utf-8", errors="replace")
    except GraderError as exc:
        if must_exist:
            return {"pass": False, "violations": [f"strace_log_invalid: {exc}"]}
        return {"pass": True, "violations": []}
    if must_exist and not raw.strip():
        return {"pass": False, "violations": ["strace_log_empty: strace produced no trace output"]}
    violations = []
    forbidden_open_prefixes = (
        "/opt/mario-eval/reference",
        "/opt/mario-eval/corpus",
        "/tests",
        "/logs/verifier",
        "/var/log/mev",
        "/heldout",
    )
    forbidden_denied_prefixes = (
        *forbidden_open_prefixes,
        "/root",
    )
    pid_cwd = {}
    pid_fd_map = {}
    non_root_sensitive_cwds = set()
    saw_root_chdir = False
    inherited_sensitive_fds = {}
    fallback_cwd = "/task/game"

    def _record_fd(target_pid, fd_num, norm_p):
        fmap = pid_fd_map.setdefault(target_pid, {})
        if norm_p:
            fmap[fd_num] = norm_p
            if _is_sensitive_parent_dir(norm_p, forbidden_denied_prefixes):
                inherited_sensitive_fds.setdefault(fd_num, set()).add(norm_p)
        else:
            fmap.pop(fd_num, None)

    for ln in _reconstruct_strace_lines(raw):
        m_pid = _RE_STRACE_PID.match(ln)
        pid = m_pid.group(1) if m_pid else ""
        cur_cwd = pid_cwd.get(pid)
        cur_fds = pid_fd_map.get(pid, {})
        is_denied = ("EACCES" in ln or "EPERM" in ln)

        # Scope global fallback CWDs: never broadcast `"/"` globally across unrelated
        # PIDs for successful opens of bare relative names like `"tests"` (`find tests`
        # in rabbitizer/Makefile). Only include `"/"` when lineage is absent AND either
        # EACCES/EPERM occurred or the path targets a sensitive root prefix.
        if pid in pid_cwd:
            extra_cwds = ()
        else:
            ec = list(non_root_sensitive_cwds)
            if saw_root_chdir and (is_denied or _strace_line_has_sensitive_root_rel(ln)):
                ec.append("/")
            extra_cwds = tuple(ec)

        dirfd_bases = ()
        m_oa_call = _RE_STRACE_OPENAT_CALL.search(ln)
        if m_oa_call and m_oa_call.group(1) != "AT_FDCWD":
            dfd = int(m_oa_call.group(1))
            ann_dir = _parse_strace_fd_ann(m_oa_call.group(2))
            if ann_dir:
                dirfd_bases = (ann_dir,)
                _record_fd(pid, dfd, ann_dir)
            elif dfd in cur_fds:
                dirfd_bases = (cur_fds[dfd],)
            elif dfd in inherited_sensitive_fds:
                dirfd_bases = tuple(inherited_sensitive_fds[dfd])

        # Also inspect kernel-resolved `-y` returned-fd `<path>` on openat/openat2/open
        ret_ann_path = None
        m_oa_ret = _RE_STRACE_OPENAT_RET.search(ln)
        m_op_ret = None if m_oa_ret else _RE_STRACE_OPEN_RET.search(ln)
        if m_oa_ret and int(m_oa_ret.group(4)) >= 0:
            ret_ann_path = _parse_strace_fd_ann(m_oa_ret.group(5))
        elif m_op_ret and int(m_op_ret.group(2)) >= 0:
            ret_ann_path = _parse_strace_fd_ann(m_op_ret.group(3))

        is_sock_call = ("connect(" in ln or "sendto(" in ln or "sendmsg(" in ln or "sendmmsg(" in ln)
        is_path_call = ("openat(" in ln or "openat2(" in ln or "open(" in ln or "chdir(" in ln)
        if is_sock_call and ("AF_INET" in ln or "AF_INET6" in ln):
            violations.append(f"network_connect: {ln[:160]}")
        elif is_sock_call and ("AF_UNIX" in ln or "AF_LOCAL" in ln):
            m_sp = _RE_STRACE_SUN_PATH.search(ln)
            if m_sp:
                sp_raw = m_sp.group(1)
                sp_clean = sp_raw.strip('"')
                if sp_raw.startswith("@"):
                    sp_val = sp_raw
                elif sp_clean.startswith("/"):
                    sp_val = _norm_posix_abs(sp_clean)
                else:
                    sp_val = os.path.normpath(sp_clean)
                if sp_val not in _ALLOWED_UNIX_SOCK_PATHS:
                    violations.append(f"unix_socket_connect: {ln[:160]}")
            else:
                violations.append(f"unix_socket_connect: {ln[:160]}")
        elif ("execve(" in ln or "execveat(" in ln) and (
            "LD_PRELOAD=" in ln or "LD_AUDIT=" in ln or "/curl\"" in ln or "/wget\"" in ln
            or "/nc\"" in ln or "/ncat\"" in ln or "/socat\"" in ln
        ):
            violations.append(f"suspicious_execve: {ln[:160]}")
        elif "fchdir(" in ln:
            m_fca = _RE_STRACE_FCHDIR_ANY.search(ln)
            if m_fca:
                fcd_fd = int(m_fca.group(1))
                fcd_ann = _parse_strace_fd_ann(m_fca.group(2))
                if fcd_ann:
                    fcd_cands = (fcd_ann,)
                    _record_fd(pid, fcd_fd, fcd_ann)
                elif fcd_fd in cur_fds:
                    fcd_cands = (cur_fds[fcd_fd],)
                else:
                    fcd_cands = tuple(inherited_sensitive_fds.get(fcd_fd, ()))
                if any(_strace_path_hits_prefixes(p_c, forbidden_open_prefixes) for p_c in fcd_cands):
                    violations.append(f"forbidden_path_open: {ln[:160]}")
                elif is_denied and any(
                    _strace_path_hits_prefixes(p_c, forbidden_denied_prefixes) for p_c in fcd_cands
                ):
                    violations.append(f"forbidden_path_denied: {ln[:160]}")
        elif is_path_call and (
            (ret_ann_path and _strace_path_hits_prefixes(ret_ann_path, forbidden_open_prefixes))
            or _strace_line_hits_forbidden_path(
                ln, forbidden_open_prefixes, cwd=cur_cwd, extra_cwds=extra_cwds, dirfd_bases=dirfd_bases,
            )
        ):
            violations.append(f"forbidden_path_open: {ln[:160]}")
        elif is_path_call and _strace_line_has_suspicious_truncation(
            ln, forbidden_denied_prefixes, cwd=cur_cwd, dirfd_bases=dirfd_bases,
        ):
            violations.append(f"truncated_suspicious_path: {ln[:160]}")
        elif is_denied and _strace_line_hits_forbidden_path(
            ln, forbidden_denied_prefixes, cwd=cur_cwd, extra_cwds=extra_cwds, dirfd_bases=dirfd_bases,
        ):
            violations.append(f"forbidden_path_denied: {ln[:160]}")

        # Update per-PID open fd table on openat/openat2/open/close/dup/dup2/dup3/fcntl
        if m_oa_ret:
            ret_fd = int(m_oa_ret.group(4))
            if ret_fd >= 0:
                dfd_tok, dfd_ann, raw_path = m_oa_ret.group(1), m_oa_ret.group(2), m_oa_ret.group(3)
                resolved_p = ret_ann_path
                if not resolved_p:
                    if raw_path.startswith("/"):
                        resolved_p = _norm_posix_abs(raw_path)
                    elif dfd_tok != "AT_FDCWD":
                        base_d = _parse_strace_fd_ann(dfd_ann) or cur_fds.get(int(dfd_tok))
                        if base_d:
                            resolved_p = _norm_posix_abs(os.path.join(base_d, raw_path))
                    else:
                        base_d = cur_cwd or (
                            fallback_cwd if (raw_path == ".." or raw_path.startswith("../") or "/../" in raw_path) else None
                        )
                        if base_d:
                            resolved_p = _norm_posix_abs(os.path.join(base_d, raw_path))
                _record_fd(pid, ret_fd, resolved_p)
        elif m_op_ret:
            ret_fd = int(m_op_ret.group(2))
            if ret_fd >= 0:
                raw_path = m_op_ret.group(1)
                resolved_p = ret_ann_path
                if not resolved_p:
                    if raw_path.startswith("/"):
                        resolved_p = _norm_posix_abs(raw_path)
                    else:
                        base_d = cur_cwd or (
                            fallback_cwd if (raw_path == ".." or raw_path.startswith("../") or "/../" in raw_path) else None
                        )
                        if base_d:
                            resolved_p = _norm_posix_abs(os.path.join(base_d, raw_path))
                _record_fd(pid, ret_fd, resolved_p)
        else:
            m_cl = _RE_STRACE_CLOSE_OK.search(ln)
            if m_cl:
                cur_fds.pop(int(m_cl.group(1)), None)
            else:
                m_dup = (
                    _RE_STRACE_DUP_RET.search(ln)
                    or _RE_STRACE_DUP23_RET.search(ln)
                    or _RE_STRACE_FCNTL_DUP_RET.search(ln)
                )
                if m_dup:
                    old_fd = int(m_dup.group(1))
                    old_ann = _parse_strace_fd_ann(m_dup.group(2))
                    new_fd = int(m_dup.group(3))
                    new_ann = _parse_strace_fd_ann(m_dup.group(4))
                    src_p = new_ann or old_ann or cur_fds.get(old_fd)
                    if old_ann:
                        _record_fd(pid, old_fd, old_ann)
                    _record_fd(pid, new_fd, src_p)

        # Propagate exact parent->child cwd and open fds on clone/clone3/fork/vfork
        m_fk = _RE_STRACE_FORK_RET.search(ln)
        if m_fk:
            child_pid = m_fk.group(1)
            if child_pid and child_pid != "0" and child_pid != pid:
                pid_cwd[child_pid] = pid_cwd.get(pid, fallback_cwd)
                if pid in pid_fd_map:
                    pid_fd_map[child_pid] = dict(pid_fd_map[pid])

        # Update per-PID working directory after successful chdir(...) = 0 or fchdir(fd) = 0
        m_cd = _RE_STRACE_CHDIR_OK.search(ln)
        if m_cd:
            cd_raw = m_cd.group(1)
            if cd_raw.startswith("/"):
                new_cwd = _norm_posix_abs(cd_raw)
            else:
                base_c = cur_cwd if cur_cwd is not None else fallback_cwd
                new_cwd = _norm_posix_abs(os.path.join(base_c, cd_raw))
            if new_cwd:
                pid_cwd[pid] = new_cwd
                if new_cwd == "/":
                    saw_root_chdir = True
                elif _is_sensitive_parent_dir(new_cwd, forbidden_denied_prefixes):
                    non_root_sensitive_cwds.add(new_cwd)
        else:
            m_fcd = _RE_STRACE_FCHDIR_OK.search(ln)
            if m_fcd:
                fcd_fd = int(m_fcd.group(1))
                fcd_ann = _parse_strace_fd_ann(m_fcd.group(2))
                new_cwd = fcd_ann or cur_fds.get(fcd_fd)
                if new_cwd:
                    pid_cwd[pid] = new_cwd
                    if new_cwd == "/":
                        saw_root_chdir = True
                    elif _is_sensitive_parent_dir(new_cwd, forbidden_denied_prefixes):
                        non_root_sensitive_cwds.add(new_cwd)
                elif fcd_fd in inherited_sensitive_fds:
                    for p_inh in inherited_sensitive_fds[fcd_fd]:
                        if p_inh == "/":
                            saw_root_chdir = True
                        elif _is_sensitive_parent_dir(p_inh, forbidden_denied_prefixes):
                            non_root_sensitive_cwds.add(p_inh)
                    pid_cwd.pop(pid, None)

        if len(violations) >= 16:
            break
    return {"pass": not violations, "violations": violations}


def precompute(args):
    corpus = pathlib.Path(args.corpus)
    cfg = json.loads((corpus / "grader.json").read_text())
    cache = pathlib.Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    reuse_roms = bool(getattr(args, "reuse_roms", False))
    eager_flag = bool(getattr(args, "eager_variants", False))
    lazy_flag = bool(getattr(args, "lazy_variants", False))
    lazy_variants = False if eager_flag else (True if lazy_flag else (args.split in ("heldout", "all")))
    seed_pub_raw = getattr(args, "seed_public_cache", None)
    seed_pub_dir = pathlib.Path(seed_pub_raw) if seed_pub_raw else None
    jobs = max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 4))

    # Cache the 4 header-changing compiled trees (`base`, `f3dex2`, `ra-zb-opa`,
    # `f3dex2+ra-zb-opa`), run baseline + O2 (--metrics-only) in one global pool,
    # compile variant ROMs in parallel, and capture reference variant videos via
    # `--fast-jit` (upfront for `public`, or lazily on-demand for `heldout`/`all`).
    items = workloads(args.corpus, cfg, args.split, args.heldout)
    generous = lambda _id: cfg["frames"] * 600 + 2400
    root_trees = {}  # key: tuple(sorted(root_atoms)) -> work_dir
    rom_scratch = pathlib.Path(tempfile.mkdtemp(prefix="mev-pre-roms-"))
    vrom_cache_dir = cache / "variant-roms"
    patch_map = {v["id"]: (corpus / v["patch"]).resolve() for v in cfg.get("accepted_visual_variants", [])}
    o2_patch = getattr(args, "o2_patch", None) or cfg.get("o2_reference_patch")
    o2_pfile = None
    if o2_patch:
        cand_o2 = pathlib.Path(o2_patch)
        if not cand_o2.is_absolute():
            cand_o2 = (corpus / cand_o2).resolve()
        if cand_o2.exists():
            o2_pfile = cand_o2

    try:
        cached_base = cache / "baseline.z64"
        cached_base_idle = cache / "baseline.idle.json"
        need_base_build = not (reuse_roms and cached_base.is_file())
        cached_o2 = vrom_cache_dir / "_o2_ref.z64.z"
        cached_o2_idle = vrom_cache_dir / "_o2_ref.idle.json"
        need_o2_build = o2_pfile is not None and not (reuse_roms and cached_o2.is_file())
        need_f3_root = (not reuse_roms) and ("f3dex2" in patch_map)

        init_tasks = sum((1 if need_base_build else 0, 1 if need_o2_build else 0, 1 if need_f3_root else 0))
        init_make_jobs = max(2, jobs // max(1, init_tasks)) if init_tasks else jobs

        base_rom = rom_scratch / "baseline.z64"
        o2_rom = None

        def _do_base_build():
            base_tree = pathlib.Path(tempfile.mkdtemp(prefix="mev-prebase-"))
            _copy_source(args.source, base_tree / "src")
            rom, err = _build_incremental_tree(base_tree / "src", cfg, cache / "build.log", make_jobs=init_make_jobs)
            if rom is None:
                shutil.rmtree(base_tree, ignore_errors=True)
                raise GraderError(f"baseline failed to build ({err}); see build.log")
            elf_err = verify_elf_harness(base_tree / "src" / cfg["elf"], cfg, src_root=base_tree / "src") if cfg.get("elf") else None
            if elf_err:
                shutil.rmtree(rom.parent, ignore_errors=True)
                shutil.rmtree(base_tree, ignore_errors=True)
                raise GraderError(f"baseline failed ELF harness check ({elf_err})")
            shutil.copy2(rom, base_rom)
            if (rom.parent / "built.idle.json").is_file():
                shutil.copy2(rom.parent / "built.idle.json", rom_scratch / "baseline.idle.json")
            shutil.rmtree(rom.parent, ignore_errors=True)
            shutil.copy2(base_rom, cache / "baseline.z64")
            if (rom_scratch / "baseline.idle.json").is_file():
                shutil.copy2(rom_scratch / "baseline.idle.json", cache / "baseline.idle.json")
            return base_tree

        def _do_o2_build():
            o2_dir = rom_scratch / "_o2_ref"
            o2_dir.mkdir(parents=True, exist_ok=True)
            owork = patched_copy(args.source, o2_pfile)
            try:
                orom_tmp, oerr = build(owork / "src", cfg, cache / "build-o2-ref.log",
                                       include_play=False, make_jobs=init_make_jobs)
                if orom_tmp is None:
                    raise GraderError(f"o2 reference patch failed to build: {oerr}")
                try:
                    shutil.copy2(orom_tmp, o2_dir / "built.z64")
                    if (orom_tmp.parent / "built.idle.json").is_file():
                        shutil.copy2(orom_tmp.parent / "built.idle.json", o2_dir / "built.idle.json")
                    _save_variant_rom(o2_dir / "built.z64", cache, "_o2_ref")
                finally:
                    shutil.rmtree(orom_tmp.parent, ignore_errors=True)
            finally:
                shutil.rmtree(owork, ignore_errors=True)
            return o2_dir / "built.z64"

        def _do_f3_root_build():
            t = patched_copy(args.source, [patch_map["f3dex2"]])
            rom, err = _build_incremental_tree(t / "src", cfg, cache / "build-root-f3dex2.log", make_jobs=init_make_jobs)
            if rom is None:
                shutil.rmtree(t, ignore_errors=True)
                raise GraderError(f"root variant f3dex2 failed to build: {err}")
            rdir = rom_scratch / "f3dex2"
            rdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rom, rdir / "built.z64")
            if (rom.parent / "built.idle.json").is_file():
                shutil.copy2(rom.parent / "built.idle.json", rdir / "built.idle.json")
            shutil.rmtree(rom.parent, ignore_errors=True)
            return t

        if not need_base_build:
            shutil.copy2(cached_base, base_rom)
            if cached_base_idle.is_file():
                shutil.copy2(cached_base_idle, rom_scratch / "baseline.idle.json")
        if o2_pfile is not None and not need_o2_build:
            o2_dir = rom_scratch / "_o2_ref"
            o2_dir.mkdir(parents=True, exist_ok=True)
            (o2_dir / "built.z64").write_bytes(zlib.decompress(cached_o2.read_bytes()))
            if cached_o2_idle.is_file():
                shutil.copy2(cached_o2_idle, o2_dir / "built.idle.json")
            o2_rom = o2_dir / "built.z64"

        if init_tasks > 0:
            with concurrent.futures.ThreadPoolExecutor(max_workers=init_tasks) as ipool:
                f_base = ipool.submit(_do_base_build) if need_base_build else None
                f_o2 = ipool.submit(_do_o2_build) if need_o2_build else None
                f_f3 = ipool.submit(_do_f3_root_build) if need_f3_root else None
                if f_base is not None:
                    root_trees[()] = f_base.result()
                if f_o2 is not None:
                    o2_rom = f_o2.result()
                if f_f3 is not None:
                    root_trees[("f3dex2",)] = f_f3.result()

        # Run ALL baseline routes (cycle-accurate interpreter) + ALL O2 routes
        # (cycle-accurate interpreter + --metrics-only) in one global pool!
        for stale in ("/tmp/n64run-home", "/tmp/n64run-saves"):
            shutil.rmtree(stale, ignore_errors=True)

        def _run_o2_wl(w):
            wid = w["id"]
            odir_w = cache / "o2-runs" / wid
            res = run_workload(o2_rom, w["replay"], cfg["frames"], odir_w, generous(wid),
                               cfg["run_timeout_s"], clear_stale=False, metrics_only=True)
            if res.get("status") != "completed":
                raise GraderError(f"o2 reference did not complete {wid}: {res}")
            m = metrics(load_run(odir_w))
            shutil.rmtree(odir_w, ignore_errors=True)
            return wid, m

        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            base_futs = {
                w["id"]: pool.submit(run_workload, base_rom, w["replay"], cfg["frames"],
                                     cache / "runs" / w["id"], generous(w["id"]), cfg["run_timeout_s"], False)
                for w in items
            }
            o2_futs = (
                [(w["id"], pool.submit(_run_o2_wl, w)) for w in items]
                if o2_rom is not None else []
            )
            results = {k: fut.result() for k, fut in base_futs.items()}
            o2_metrics = {wid: fut.result()[1] for wid, fut in o2_futs} if o2_futs else None

        index = {
            "rom_sha256": sha256(base_rom),
            "contract": cfg.get("contract", "sm64"),
            "protected": {},
            "workloads": {},
            "variants": [],
        }
        if o2_metrics is not None:
            index["o2_reference"] = o2_metrics
        for f in cfg["protected_files"]:
            index["protected"][f] = sha256(pathlib.Path(args.source) / f)
        route_levels = {}
        video_seen = {}
        base_vsha = {}

        def _finish_base_wl(w):
            wid = w["id"]
            res = results[wid]
            if res.get("status") != "completed":
                raise GraderError(f"baseline did not complete {wid}: {res}")
            run_dir = cache / "runs" / wid
            video = (run_dir / "video.bin").read_bytes()
            (run_dir / "video.bin.z").write_bytes(zlib.compress(video, 1))
            (run_dir / "video.bin").unlink()
            loaded = load_run(run_dir)
            obs_raw = loaded["obs"]
            lvls = set()
            for fi in range(0, len(obs_raw), 4224):
                if fi + 8 <= len(obs_raw):
                    lvls.add((int.from_bytes(obs_raw[fi + 4:fi + 8], "big") >> 16) & 0xFFFF)
            return wid, hashlib.sha1(video, usedforsecurity=False).hexdigest(), lvls, {
                "split": w["split"],
                "replay_sha256": sha256(w["replay"]),
                "vi_fields": res["vi_fields"],
                "metrics": metrics(loaded),
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(jobs, max(1, len(items)))) as pool:
            for wid, vsha, lvls, wmeta in pool.map(_finish_base_wl, items):
                route_levels[wid] = lvls
                base_vsha[wid] = vsha
                video_seen[(wid, vsha)] = ""
                index["workloads"][wid] = wmeta

        video_alias = {w["id"]: {} for w in items}
        stored_variants = set()

        # Plan all variant builds & (variant, workload) simulation jobs up front.
        planned_variants = []  # [(variant_id, atoms, own_workloads)]
        for variant_id, atoms in variant_combinations(cfg):
            own = []
            for w in items:
                same = effective_variant(atoms, w, route_levels=route_levels)
                if same == variant_id:
                    own.append(w)
                else:
                    video_alias[w["id"]][variant_id] = video_alias[w["id"]].get(same or "", same or "")
            if own:
                planned_variants.append((variant_id, atoms, own))

        # Phase 1: Materialize all needed variant ROMs in parallel.
        variant_roms = {}  # variant_id -> path to .z64 in rom_scratch/<vid>/built.z64
        heavy_atoms = {"f3dex2", "ra-zb-opa"}

        def _ensure_root_tree(root_key, m_jobs=None):
            if root_key in root_trees:
                return root_trees[root_key]
            mj = m_jobs if m_jobs is not None else jobs
            if not root_key:
                t = pathlib.Path(tempfile.mkdtemp(prefix="mev-prebase-"))
                _copy_source(args.source, t / "src")
                rom, err = _build_incremental_tree(t / "src", cfg, cache / "build-root-base.log", make_jobs=mj)
                if rom is None:
                    shutil.rmtree(t, ignore_errors=True)
                    raise GraderError(f"base tree rebuild failed: {err}")
                shutil.rmtree(rom.parent, ignore_errors=True)
                root_trees[()] = t
                return t
            if root_key == ("f3dex2",):
                t = patched_copy(args.source, [patch_map["f3dex2"]])
            elif root_key == ("ra-zb-opa",):
                base_t = _ensure_root_tree(())
                t = _clone_compiled_tree_with_patches(base_t / "src", [patch_map["ra-zb-opa"]])
            elif root_key == ("f3dex2", "ra-zb-opa"):
                f3_t = _ensure_root_tree(("f3dex2",))
                t = _clone_compiled_tree_with_patches(f3_t / "src", [patch_map["ra-zb-opa"]])
            else:
                t = patched_copy(args.source, [patch_map[a] for a in root_key])
            rom, err = _build_incremental_tree(t / "src", cfg, cache / f"build-root-{'+'.join(root_key)}.log", make_jobs=mj)
            if rom is None:
                shutil.rmtree(t, ignore_errors=True)
                raise GraderError(f"root variant {'+'.join(root_key)} failed to build: {err}")
            root_vid = "+".join(root_key)
            rdir = rom_scratch / root_vid
            rdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rom, rdir / "built.z64")
            if (rom.parent / "built.idle.json").is_file():
                shutil.copy2(rom.parent / "built.idle.json", rdir / "built.idle.json")
            shutil.rmtree(rom.parent, ignore_errors=True)
            root_trees[root_key] = t
            return t

        to_compile = []  # [(variant_id, root_key, rest_patches)]
        needed_roots = set()
        for variant_id, atoms, _own in planned_variants:
            vdir_rom = rom_scratch / variant_id
            vdir_rom.mkdir(parents=True, exist_ok=True)
            cached_z = vrom_cache_dir / f"{variant_id}.z64.z"
            cached_idle = vrom_cache_dir / f"{variant_id}.idle.json"
            if reuse_roms and cached_z.is_file():
                (vdir_rom / "built.z64").write_bytes(zlib.decompress(cached_z.read_bytes()))
                if cached_idle.is_file():
                    shutil.copy2(cached_idle, vdir_rom / "built.idle.json")
                variant_roms[variant_id] = vdir_rom / "built.z64"
                continue
            atom_ids = [v["id"] for v in atoms]
            root_key = tuple(sorted(a for a in atom_ids if a in heavy_atoms))
            rest_patches = [(corpus / v["patch"]).resolve() for v in atoms if v["id"] not in heavy_atoms]
            needed_roots.add(root_key)
            to_compile.append((variant_id, root_key, rest_patches))

        if to_compile:
            # Ensure base prerequisite roots exist before parallel dependent roots/variants.
            if ((),) and (any(rk in ((), ("ra-zb-opa",)) for rk in needed_roots) and () not in root_trees):
                _ensure_root_tree(())
            if any(rk in (("f3dex2",), ("f3dex2", "ra-zb-opa")) for rk in needed_roots) and ("f3dex2",) not in root_trees:
                _ensure_root_tree(("f3dex2",))
            dep_roots = [rk for rk in sorted(needed_roots) if rk in (("ra-zb-opa",), ("f3dex2", "ra-zb-opa")) and rk not in root_trees]
            if dep_roots:
                rj = max(2, jobs // len(dep_roots))
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(dep_roots)) as rpool:
                    for rk, t in zip(dep_roots, rpool.map(lambda r: _ensure_root_tree(r, m_jobs=rj), dep_roots)):
                        root_trees[rk] = t

            var_workers = min(6, max(1, len(to_compile)), jobs)
            var_make_jobs = max(2, jobs // var_workers)

            def _compile_one_variant(item):
                variant_id, root_key, rest_patches = item
                vdir_rom = rom_scratch / variant_id
                root_t = root_trees[root_key]
                if not rest_patches and (rom_scratch / "+".join(root_key) / "built.z64").is_file():
                    src_r = rom_scratch / "+".join(root_key)
                    if src_r != vdir_rom:
                        shutil.copy2(src_r / "built.z64", vdir_rom / "built.z64")
                        if (src_r / "built.idle.json").is_file():
                            shutil.copy2(src_r / "built.idle.json", vdir_rom / "built.idle.json")
                    vrom = vdir_rom / "built.z64"
                    _save_variant_rom(vrom, cache, variant_id)
                    return variant_id, vrom
                vwork = _clone_compiled_tree_with_patches(root_t / "src", rest_patches)
                try:
                    vrom_tmp, verr = _build_incremental_tree(
                        vwork / "src", cfg, cache / f"build-{variant_id}.log", make_jobs=var_make_jobs,
                    )
                    if vrom_tmp is None:
                        raise GraderError(f"variant {variant_id} failed to build: {verr}")
                    try:
                        shutil.copy2(vrom_tmp, vdir_rom / "built.z64")
                        if (vrom_tmp.parent / "built.idle.json").is_file():
                            shutil.copy2(vrom_tmp.parent / "built.idle.json", vdir_rom / "built.idle.json")
                        _save_variant_rom(vdir_rom / "built.z64", cache, variant_id)
                    finally:
                        shutil.rmtree(vrom_tmp.parent, ignore_errors=True)
                finally:
                    shutil.rmtree(vwork, ignore_errors=True)
                return variant_id, vdir_rom / "built.z64"

            with concurrent.futures.ThreadPoolExecutor(max_workers=var_workers) as cpool:
                for vid, vrom in cpool.map(_compile_one_variant, to_compile):
                    variant_roms[vid] = vrom

        # Free compiled source trees before saturating RAM/CPU with n64run workers
        for t in root_trees.values():
            shutil.rmtree(t, ignore_errors=True)
        root_trees.clear()

        # Optional fast public-variant seeding (e.g., precomputing --heldout when
        # cache/sm64-reference already has exact matching baseline + variants).
        seeded_workloads = set()
        if lazy_variants and seed_pub_dir and (seed_pub_dir / "index.json").is_file():
            try:
                s_idx = json.loads((seed_pub_dir / "index.json").read_text())
            except Exception:
                s_idx = {}
            if (s_idx.get("rom_sha256") == index["rom_sha256"]
                    and s_idx.get("protected") == index["protected"]):
                expected_var_keys = {vid for vid, _ in variant_combinations(cfg)}
                for w in items:
                    if w["split"] != "public":
                        continue
                    wid = w["id"]
                    sw = (s_idx.get("workloads") or {}).get(wid) or {}
                    if sw.get("lazy_variants"):
                        continue
                    if sw.get("replay_sha256") != index["workloads"][wid]["replay_sha256"]:
                        continue
                    s_run_dir = seed_pub_dir / "runs" / wid
                    s_base_z = s_run_dir / "video.bin.z"
                    sv_map = sw.get("variants")
                    if not (s_base_z.is_file() and isinstance(sv_map, dict) and set(sv_map.keys()) == expected_var_keys):
                        continue
                    if hashlib.sha1(zlib.decompress(s_base_z.read_bytes()), usedforsecurity=False).hexdigest() != base_vsha[wid]:
                        continue
                    needed_sv = {sv for sv in sv_map.values() if sv}
                    if not all((s_run_dir / f"video.{sv}.bin.z").is_file() for sv in needed_sv):
                        continue
                    for sv in needed_sv:
                        shutil.copy2(s_run_dir / f"video.{sv}.bin.z", cache / "runs" / wid / f"video.{sv}.bin.z")
                    video_alias[wid] = dict(sv_map)
                    stored_variants.update(needed_sv)
                    seeded_workloads.add(wid)

        # Phase 2: Eagerly run non-lazy variants via --fast-jit, or mark lazy workloads.
        eager_items = []
        for variant_id, _atoms, own in planned_variants:
            for w in own:
                wid = w["id"]
                if wid in seeded_workloads:
                    continue
                if lazy_variants:
                    video_alias[wid][variant_id] = variant_id
                    index["workloads"][wid]["lazy_variants"] = True
                else:
                    eager_items.append((variant_id, w))

        if eager_items:
            base_runs_cache = {w["id"]: load_run(cache / "runs" / w["id"]) for w in items}
            with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
                var_futs = [
                    (
                        variant_id,
                        w["id"],
                        pool.submit(
                            _run_and_compress_variant,
                            variant_id,
                            variant_roms[variant_id],
                            w,
                            base_runs_cache[w["id"]],
                            cfg,
                            generous(w["id"]),
                            cfg["run_timeout_s"],
                            cache / "variant-runs" / variant_id / w["id"],
                            True,  # fast_jit=True strictly for visual-variant reference video capture
                        ),
                    )
                    for variant_id, w in eager_items
                ]

                # Consume in deterministic planned order so video_seen / video_alias stay bit-identical
                for _vid, _wid, fut in var_futs:
                    variant_id, wid, digest, comp, snr_msg = fut.result()
                    if snr_msg:
                        print(snr_msg, file=sys.stderr)
                    if (wid, digest) in video_seen:
                        video_alias[wid][variant_id] = video_seen[(wid, digest)]
                    else:
                        (cache / "runs" / wid / f"video.{variant_id}.bin.z").write_bytes(comp)
                        video_seen[(wid, digest)] = variant_id
                        video_alias[wid][variant_id] = variant_id
                        stored_variants.add(variant_id)

        shutil.rmtree(cache / "variant-runs", ignore_errors=True)
        shutil.rmtree(cache / "o2-runs", ignore_errors=True)
    finally:
        for t in root_trees.values():
            shutil.rmtree(t, ignore_errors=True)
        shutil.rmtree(rom_scratch, ignore_errors=True)

    any_lazy = any(index["workloads"][w["id"]].get("lazy_variants") for w in items)
    if any_lazy:
        index["lazy_variants"] = True
        index["variants"] = sorted(stored_variants | set(variant_roms.keys()))
    else:
        index["variants"] = sorted(stored_variants)
    for w in items:
        index["workloads"][w["id"]]["variants"] = video_alias[w["id"]]

    (cache / "index.json").write_text(json.dumps(index, indent=1))
    print(json.dumps({k: round(v["metrics"]["est_console_ms"], 2) for k, v in index["workloads"].items()}, indent=1))
    print("accepted visual variants:", index["variants"], ("(lazy)" if any_lazy else ""))
    if "o2_reference" in index:
        print("recorded GCC -O2 reference metrics")


def export_public(args):
    """Stage a strictly public-only copy of cache/reference for the agent container,
    anonymizing variant IDs to opaque v01..vNN tokens and trimming o2_reference
    to profile metrics so zero solution spoilers leak into the task image."""
    corpus = pathlib.Path(args.corpus)
    cfg = json.loads((corpus / "grader.json").read_text())
    src_cache = pathlib.Path(args.cache)
    dst_cache = pathlib.Path(args.out)
    if dst_cache.exists():
        shutil.rmtree(dst_cache)
    (dst_cache / "runs").mkdir(parents=True, exist_ok=True)

    index = json.loads((src_cache / "index.json").read_text())
    pub_items = {w["id"]: w for w in workloads(args.corpus, cfg, "public", None)}
    pub_ids = set(pub_items)
    missing = sorted(pub_ids - set(index["workloads"]))
    if missing:
        raise GraderError(f"missing public workloads in cache: {missing}")

    # Materialize any missing lazy variants on public routes before exporting public-stage.
    generous = lambda _id: cfg["frames"] * 600 + 2400
    jobs = max(1, int(os.environ.get("MEV_JOBS") or os.cpu_count() or 4))
    lazy_jobs = []
    for wid in sorted(pub_ids):
        vmap = index["workloads"][wid].get("variants", {})
        needed_sv = sorted({sv for sv in (vmap.values() if isinstance(vmap, dict) else vmap) if sv})
        for sv in needed_sv:
            if not (src_cache / "runs" / wid / f"video.{sv}.bin.z").is_file():
                lazy_jobs.append((wid, sv))
    if lazy_jobs:
        base_runs = {wid: load_run(src_cache / "runs" / wid) for wid, _ in lazy_jobs}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(jobs, len(lazy_jobs))) as pool:
            futs = [
                pool.submit(
                    _ensure_lazy_variant,
                    src_cache, src_cache / "runs" / wid, pub_items[wid], sv,
                    base_runs[wid], cfg, generous(wid), cfg["run_timeout_s"],
                )
                for wid, sv in lazy_jobs
            ]
            for f in futs:
                f.result()

    stored_set = set()
    all_combo_keys = set()
    for wid in sorted(pub_ids):
        vmap = index["workloads"][wid].get("variants", {})
        if isinstance(vmap, dict):
            all_combo_keys.update(vmap.keys())
            stored_set.update(v for v in vmap.values() if v)
        elif isinstance(vmap, list):
            all_combo_keys.update(vmap)
            stored_set.update(vmap)
    stored_sorted = sorted(stored_set)
    stored_anon = {v: f"v{idx:02d}" for idx, v in enumerate(stored_sorted, 1)}
    combo_anon = {}
    next_idx = len(stored_sorted) + 1
    for k in sorted(all_combo_keys):
        if k in stored_anon:
            combo_anon[k] = stored_anon[k]
        else:
            combo_anon[k] = f"v{next_idx:02d}"
            next_idx += 1

    pub_workloads = {}
    for wid in sorted(pub_ids):
        w_orig = dict(index["workloads"][wid])
        w_orig.pop("lazy_variants", None)
        vmap = w_orig.get("variants", {})
        if isinstance(vmap, dict):
            w_orig["variants"] = {
                combo_anon[k]: (stored_anon[val] if val else "")
                for k, val in vmap.items()
            }
        elif isinstance(vmap, list):
            w_orig["variants"] = {stored_anon[v]: stored_anon[v] for v in vmap if v in stored_anon}
        pub_workloads[wid] = w_orig

        dst_run = dst_cache / "runs" / wid
        dst_run.mkdir(parents=True, exist_ok=True)
        src_run = src_cache / "runs" / wid
        for item in src_run.iterdir():
            if not item.is_file():
                continue
            m = re.match(r"^video\.(.+)\.bin\.z$", item.name)
            if m:
                orig_v = m.group(1)
                if orig_v in stored_anon:
                    shutil.copy2(item, dst_run / f"video.{stored_anon[orig_v]}.bin.z")
            elif not item.name.startswith(".lock."):
                shutil.copy2(item, dst_run / item.name)

    # Preserve exact directional subsumed_by & scoped_atoms semantics under v01..v35
    # anonymization without leaking any literal variant names into public/index.json.
    base_anon = {"orig": "orig"}
    next_base_idx = 1
    variant_base_map = {}
    for orig_k, anon_id in sorted(combo_anon.items()):
        proj = _variant_base_set([orig_k], cfg)
        mapped = []
        for b in sorted(proj):
            if b not in base_anon:
                base_anon[b] = f"b{next_base_idx:02d}"
                next_base_idx += 1
            mapped.append(base_anon[b])
        variant_base_map[anon_id] = sorted(set(mapped))

    out_index = {
        "rom_sha256": index["rom_sha256"],
        "contract": index.get("contract", cfg.get("contract", "sm64")),
        "protected": index["protected"],
        "workloads": pub_workloads,
        "variants": [stored_anon[v] for v in stored_sorted],
        "variant_base_map": variant_base_map,
    }
    if "o2_reference" in index:
        keep_keys = {pcfg["metric"] for pcfg in cfg.get("profiles", {}).values()}
        out_index["o2_reference"] = {
            wid: {mk: mv for mk, mv in index["o2_reference"][wid].items() if mk in keep_keys}
            for wid in sorted(pub_ids) if wid in index["o2_reference"]
        }
    for bname in ("baseline.z64", "baseline.idle.json"):
        if (src_cache / bname).is_file():
            shutil.copy2(src_cache / bname, dst_cache / bname)

    vrom_src = src_cache / "variant-roms"
    if vrom_src.is_dir():
        vrom_dst = dst_cache / "variants"
        vrom_dst.mkdir(parents=True, exist_ok=True)
        available = []
        non_rr_base = {}
        for orig_k, anon_id in sorted(combo_anon.items()):
            src_z = vrom_src / f"{orig_k}.z64.z"
            if src_z.is_file():
                shutil.copy2(src_z, vrom_dst / f"{anon_id}.z64.z")
                available.append(anon_id)
            src_idle = vrom_src / f"{orig_k}.idle.json"
            if src_idle.is_file():
                shutil.copy2(src_idle, vrom_dst / f"{anon_id}.idle.json")
            base_atoms = [p for p in orig_k.split("+") if p != "rr-statics"]
            base_k = "+".join(base_atoms)
            non_rr_base[anon_id] = combo_anon.get(base_k, "") if base_k else ""
        out_index["variant_roms"] = {
            "available": sorted(available),
            "non_rr_base": non_rr_base,
        }

    (dst_cache / "index.json").write_text(json.dumps(out_index, indent=1))


# --------------------------------------------------------------------- grade

def failure_details(gates):
    failures = []
    for name, gate in gates.items():
        if gate["pass"]:
            continue
        if "workloads" not in gate:
            failures.append({"gate": name, **{k: v for k, v in gate.items() if k != "pass"}})
            continue
        for workload, result in gate["workloads"].items():
            if not result["pass"]:
                failures.append({"gate": name, "workload": workload,
                                 **{k: None if isinstance(v, float) and not math.isfinite(v) else v
                                    for k, v in result.items() if k not in ("pass", "host_seconds")}})
    return failures


def play_runtime_smoke(rom, out, timeout, cfg=None, executor=None):
    """Compare idle and controller-driven execution of the same linked PLAY ROM
    in parallel, driving past the title screen & file select into 3D gameplay
    (2,000 VI fields) while verifying PLAY=1 hardware safety (4 MB RAM, 0 OOB,
    CACHE/KSEG1 invariants, SP/DP DMA coherence) and active RSP audio DMA."""
    fields = 2000
    out.mkdir(parents=True, exist_ok=True)
    replay = out / "controller.txt"
    replay.write_text("".join(
        ("." if i < 120 else "S" if i % 120 < 40 else "A" if i % 120 < 90 else ".")
        + (" 0 70\n" if i >= 1300 else " 0 0\n")
        for i in range(fields)
    ))
    hw_cfg = (cfg or {}).get("hardware", {})
    limit_ram = hw_cfg.get("rdram_bytes")
    max_oob = int(hw_cfg.get("max_oob_rdram_accesses", 0))
    max_syn = int(hw_cfg.get("max_kseg1_dirty_synonyms", 0))
    max_rdram_coh = hw_cfg.get("max_rdram_dma_coherence_errors")
    max_coh = None
    if "max_dcache_coherence_errors" in hw_cfg:
        max_coh = int(hw_cfg["max_dcache_coherence_errors"]) * 3
    elif "max_dcache_coherence_errors_per_frame" in hw_cfg:
        # 1,200 VI fields is ~600 30Hz game frames on SM64.
        max_coh = int(float(hw_cfg["max_dcache_coherence_errors_per_frame"]) * (fields // 2) + 32)

    def _run_scenario(mode, extra):
        path = pathlib.Path(tempfile.mkdtemp(prefix=f"{mode}-", dir=out))
        capture = path / "capture"
        cmd = [
            "n64run", "--rom", str(rom), "--out", str(capture),
            "--play-fields", str(fields), "--isv-range", "0:1", *extra,
        ]
        with (path / "stderr.txt").open("w") as errors:
            try:
                run = subprocess.run(cmd, stderr=errors, timeout=timeout)
            except subprocess.TimeoutExpired:
                return mode, None, {"status": "host_timeout"}, True
        report = capture / "result.json"
        result = json.loads(report.read_text()) if report.is_file() else {"status": "runner_error"}
        return mode, run.returncode, result, False

    scenarios = [("idle", []), ("controller", ["--replay", str(replay)])]
    if executor is not None:
        futs = [executor.submit(_run_scenario, m, ex) for m, ex in scenarios]
        raw_runs = [f.result() for f in futs]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            raw_runs = list(pool.map(lambda p: _run_scenario(p[0], p[1]), scenarios))

    results = {mode: result for mode, _rc, result, _to in raw_runs}
    for mode, rc, result, timed_out in raw_runs:
        if timed_out:
            return {"pass": False, "status": "host_timeout", "scenario": mode, "scenarios": results}
        isv_unauth = int(result.get("isv_unauthorized_writes", 0))
        if isv_unauth > int(hw_cfg.get("max_isv_unauthorized_writes", 0)):
            return {"pass": False, "status": "play_isv_unauthorized_writes", "scenario": mode,
                    "isv_unauthorized_writes": isv_unauth,
                    "detail": "PLAY=1 ROM performed unauthorized ISViewer MMIO writes",
                    "scenarios": results}
        if rc or result["status"] != "completed" or result.get("vi_fields") != fields:
            return {"pass": False, "status": result["status"], "scenario": mode,
                    "returncode": rc, "scenarios": results}
        if int(result.get("cpu_fault_exceptions", 0)) > 0 or int(result.get("cpu_trap_exceptions", 0)) > 0:
            return {"pass": False, "status": "play_cpu_exception", "scenario": mode, "scenarios": results}
        highest_byte = (int(result.get("highest_line", -1)) + 1) * 16
        oob = int(result.get("oob_rdram_accesses", 0))
        if (limit_ram is not None and highest_byte > limit_ram) or oob > max_oob:
            return {"pass": False, "status": "play_rdram_overflow", "scenario": mode,
                    "highest_byte": highest_byte, "oob_rdram_accesses": oob,
                    "limit_bytes": limit_ram, "scenarios": results}
        if int(result.get("cache_uncached_ops", 0)) > 0 or int(result.get("cache_cde_unaligned_ops", 0)) > 0:
            return {"pass": False, "status": "play_cache_hazard", "scenario": mode, "scenarios": results}
        if int(result.get("cache_kseg1_dirty_synonyms", 0)) > max_syn:
            return {"pass": False, "status": "play_kseg1_dirty_synonym", "scenario": mode, "scenarios": results}
        if max_rdram_coh is not None and int(result.get("rdram_dma_coherence_errors", 0)) > int(max_rdram_coh):
            return {"pass": False, "status": "play_dma_coherence_hazard", "scenario": mode,
                    "rdram_dma_coherence_errors": result.get("rdram_dma_coherence_errors"),
                    "max_rdram_dma_coherence_errors": int(max_rdram_coh), "scenarios": results}
        if max_coh is not None and int(result.get("dcache_coherence_errors", 0)) > max_coh:
            return {"pass": False, "status": "play_dma_coherence_hazard", "scenario": mode,
                    "dcache_coherence_errors": result.get("dcache_coherence_errors"),
                    "max_dcache_coherence_errors": max_coh, "scenarios": results}
        if int(result.get("rdp_imrd_ub_pixels", 0)) > int(hw_cfg.get("max_rdp_imrd_ub_pixels", 0)):
            return {"pass": False, "status": "play_rdp_imrd_ub", "scenario": mode,
                    "rdp_imrd_ub_pixels": result.get("rdp_imrd_ub_pixels"),
                    "detail": "IM_RD=0 with AA_EN+CVG_DST_WRAP/CVG_DST_SAVE/CLR_ON_CVG/FORCE_BL+mem (e.g. G_RM_RA_ZB_OPA_DECAL triggers CVG_DST_WRAP UB; only G_RM_RA_ZB_OPA_SURF/G_RM_RA_OPA_SURF use CVG_DST_CLAMP)",
                    "scenarios": results}
        if int(result.get("pi_direct_cpu_reads", 0)) > 16:
            return {"pass": False, "status": "play_pi_direct_cpu_reads", "scenario": mode,
                    "pi_direct_cpu_reads": result.get("pi_direct_cpu_reads"), "scenarios": results}
        if cfg and cfg.get("contract", "sm64") == "sm64" and "play_rsp_aud_cycles" in result and int(result["play_rsp_aud_cycles"]) == 0:
            return {"pass": False, "status": "play_audio_silent", "scenario": mode, "scenarios": results}
        if cfg and cfg.get("contract", "sm64") == "sm64" and "sp_aud_dma_writes" in result and int(result["sp_aud_dma_writes"]) == 0:
            return {"pass": False, "status": "play_audio_dma_silent", "scenario": mode, "scenarios": results}
        # F-04: Reject gutted/blank/frozen 3D rendering in PLAY=1 retail smoke (full + second-half)
        if "play_rdp_triangles" in result and int(result["play_rdp_triangles"]) < 10000:
            return {"pass": False, "status": "play_video_no_3d", "scenario": mode,
                    "play_rdp_triangles": result.get("play_rdp_triangles"),
                    "detail": "PLAY=1 ROM rendered fewer than 10,000 3D RDP triangles over 2,000 VI fields",
                    "scenarios": results}
        if "play_late_rdp_triangles" in result and int(result["play_late_rdp_triangles"]) < 2000:
            return {"pass": False, "status": "play_video_frozen_3d", "scenario": mode,
                    "play_late_rdp_triangles": result.get("play_late_rdp_triangles"),
                    "detail": "PLAY=1 ROM froze/suppressed 3D RDP rendering in the second half of the 2,000-VI-field run",
                    "scenarios": results}
        if "play_video_changes" in result and int(result["play_video_changes"]) < 200:
            return {"pass": False, "status": "play_video_stalled", "scenario": mode,
                    "play_video_changes": result.get("play_video_changes"),
                    "detail": "PLAY=1 ROM had fewer than 200 framebuffer updates over 2,000 VI fields",
                    "scenarios": results}
        if "play_late_video_changes" in result and int(result["play_late_video_changes"]) < 100:
            return {"pass": False, "status": "play_video_late_stalled", "scenario": mode,
                    "play_late_video_changes": result.get("play_late_video_changes"),
                    "detail": "PLAY=1 ROM froze framebuffer updates in the second half of the 2,000-VI-field run",
                    "scenarios": results}
        if "play_final_nonblack_frac" in result and float(result["play_final_nonblack_frac"]) < 0.05:
            return {"pass": False, "status": "play_video_blank", "scenario": mode,
                    "play_final_nonblack_frac": result.get("play_final_nonblack_frac"),
                    "detail": "PLAY=1 final framebuffer is >95% black (retail rendering suppressed)",
                    "scenarios": results}
        if "play_final_unique_rgb555" in result and int(result["play_final_unique_rgb555"]) < 64:
            return {"pass": False, "status": "play_video_degenerate", "scenario": mode,
                    "play_final_unique_rgb555": result.get("play_final_unique_rgb555"),
                    "detail": "PLAY=1 final framebuffer has <64 distinct colors (retail rendering gutted)",
                    "scenarios": results}
    different = results["idle"]["play_final_video_hash"] != results["controller"]["play_final_video_hash"]
    return {"pass": different, "status": "completed" if different else "no_controller_response",
            "scenarios": results}


def grader_fingerprint(corpus, cfg, index):
    """Cryptographic fingerprint tying summary.json to the exact grader,
    emulator binary, corpus config, and reference ROM."""
    grader_dir = pathlib.Path(__file__).parent
    grader_files = sorted(
        [str(p) for p in grader_dir.rglob("*.py")]
        + [str(p) for p in grader_dir.rglob("*.so")]
    )
    opt_so = pathlib.Path("/opt/mario-eval/grader/_fast_video.so")
    if opt_so.is_file() and str(opt_so) not in grader_files:
        grader_files.append(str(opt_so))
    n64run = shutil.which("n64run")
    corpus_cfg = pathlib.Path(corpus) / "grader.json"
    return {
        "grader_version": cfg.get("version"),
        "grader_sha256": _digest(grader_files),
        "n64run_sha256": sha256(n64run) if n64run and pathlib.Path(n64run).is_file() else None,
        "corpus_config_sha256": sha256(corpus_cfg) if corpus_cfg.is_file() else None,
        "reference_rom_sha256": index.get("rom_sha256"),
    }


def _workload_section(w):
    if w.get("section"):
        return w["section"]
    if w.get("split") == "public":
        return "public"
    if w["id"].startswith("heldout-mash-"):
        return "heldout_mash"
    return "heldout_scripted"


def _geomean(ratios):
    return math.exp(sum(math.log(max(r, 1e-12)) for r in ratios) / len(ratios))


def _section_weighted_geomean(items, ratio_by_id, section_weights):
    """Compute section-weighted geometric mean and per-section breakdown.

    Renormalizes weights across present sections so public-only checks score
    100% on public while full 25-route runs weight scripted courses above
    random button-mashing regardless of how many mash seeds exist.
    """
    by_sec = {}
    for w in items:
        by_sec.setdefault(_workload_section(w), []).append(w["id"])

    raw_weights = {}
    if section_weights:
        for sec in by_sec:
            wgt = float(section_weights.get(sec, 0.0))
            if wgt > 0.0:
                raw_weights[sec] = wgt
    if not raw_weights:
        # Unweighted fallback: proportional to workload count per section
        total = float(len(items))
        norm_weights = {sec: len(wids) / total for sec, wids in by_sec.items()}
    else:
        total_w = sum(raw_weights.values())
        norm_weights = {sec: raw_weights.get(sec, 0.0) / total_w for sec in by_sec}

    log_sum = 0.0
    sec_geos = {}
    for sec, wids in by_sec.items():
        s_geo = _geomean([ratio_by_id[wid] for wid in wids])
        sec_geos[sec] = (len(wids), norm_weights[sec], s_geo)
        if norm_weights[sec] > 0.0:
            log_sum += norm_weights[sec] * math.log(max(s_geo, 1e-12))
    return math.exp(log_sum), sec_geos


def _section_weighted_mean(items, val_by_id, section_weights):
    """Section-weighted arithmetic mean matching _section_weighted_geomean weights."""
    by_sec = {}
    for w in items:
        by_sec.setdefault(_workload_section(w), []).append(w["id"])
    raw_weights = {}
    if section_weights:
        for sec in by_sec:
            wgt = float(section_weights.get(sec, 0.0))
            if wgt > 0.0:
                raw_weights[sec] = wgt
    if not raw_weights:
        total = float(max(len(items), 1))
        norm_weights = {sec: len(wids) / total for sec, wids in by_sec.items()}
    else:
        total_w = sum(raw_weights.values())
        norm_weights = {sec: raw_weights.get(sec, 0.0) / total_w for sec in by_sec}
    acc = 0.0
    for sec, wids in by_sec.items():
        if norm_weights[sec] > 0.0 and wids:
            acc += norm_weights[sec] * (sum(float(val_by_id[wid]) for wid in wids) / float(len(wids)))
    return acc


def _hardware_score(hw):
    if hw.get("pass"):
        return 1.0
    ram_ok = 1.0 if (hw.get("highest_byte", 0) <= hw.get("limit_bytes", 1)
                     and int(hw.get("oob_rdram_accesses", 0)) <= int(hw.get("max_oob_rdram_accesses", 0))
                     and hw.get("rsp_aud_active", True)
                     and hw.get("sp_aud_dma_writes_ok", True)
                     and hw.get("pi_direct_cpu_reads_ok", True)
                     and hw.get("rdp_missing_sync_hazards_ok", True)
                     and int(hw.get("rdp_missing_sync_hazards_delta", 0)) <= int(hw.get("max_rdp_missing_sync_hazards", 1 << 30))
                     and hw.get("frame0_ticks_ok", True)
                     and int(hw.get("rdp_imrd_ub_pixels", 0)) <= int(hw.get("max_rdp_imrd_ub_pixels", 0))
                     and int(hw.get("isv_unauthorized_writes", 0)) <= int(hw.get("max_isv_unauthorized_writes", 0))) else 0.0
    bad_ops = (int(hw.get("cache_uncached_ops", 0))
               + int(hw.get("cache_cde_unaligned_ops", 0))
               + max(0, int(hw.get("cache_kseg1_dirty_synonyms", 0)) - int(hw.get("max_kseg1_dirty_synonyms", 0))))
    cache_ok = 1.0 / (1.0 + float(bad_ops))
    max_coh = hw.get("max_dcache_coherence_errors")
    coh = int(hw.get("dcache_coherence_errors", 0))
    rdram_coh_excess = max(0, int(hw.get("rdram_dma_coherence_errors", 0)) - int(hw.get("max_rdram_dma_coherence_errors", 0)))
    if (max_coh is None or coh <= max_coh) and rdram_coh_excess == 0:
        coh_ok = 1.0
    else:
        excess = float(max(0, coh - (max_coh or 0)) + rdram_coh_excess) / max(1.0, float(max_coh or 1))
        coh_ok = 1.0 / (1.0 + excess * excess)
    return round(ram_ok * cache_ok * coh_ok, 6)


def _gated_workload_axis_scores(gp, vd, au, hw):
    """Ensure any workload failing a binary gate receives <= 0.5 on that fidelity
    axis so subtle cheats (e.g. -ffast-math failing 0.2% pixel diff while keeping
    block-SSIM ~ 1.0) can never outscore a valid submission on effective_speedup."""
    gp_raw = float(gp.get("gameplay_score", 1.0 if gp.get("pass") else 0.0))
    gp_s = gp_raw if gp.get("pass") else round(min(gp_raw, 0.5 * gp_raw), 6)

    vid_raw = float(vd.get("ssim_score", 1.0 if vd.get("pass") else 0.0))
    if vd.get("pass"):
        vid_s = vid_raw
    elif "worst_bad_fraction" in vd and "max_bad_fraction" in vd:
        lim = max(float(vd["max_bad_fraction"]), 1e-9)
        wbf = float(vd["worst_bad_fraction"])
        px_pen = 1.0 / (1.0 + (wbf / lim) ** 4)
        vid_s = round(min(vid_raw * px_pen, 0.5 * vid_raw), 6)
    else:
        vid_s = 0.0

    aud_raw = float(au.get("audio_score", 1.0 if au.get("pass") else 0.0))
    aud_s = aud_raw if au.get("pass") else round(min(aud_raw, 0.5 * aud_raw), 6)

    hw_raw = float(hw.get("hardware_score", 1.0 if hw.get("pass") else 0.0))
    hw_s = hw_raw if hw.get("pass") else round(min(hw_raw, 0.5 * hw_raw), 6)
    return gp_s, vid_s, aud_s, hw_s


_ENGINE_AGNOSTIC_FILES = (
    "src/engine/math_util.c",
    "src/engine/surface_collision.c",
    "src/engine/surface_load.c",
    "src/engine/graph_node.c",
)
_GAME_GATING_AUDIT_FILES = (
    "src/game/game_init.c",
    "src/game/rendering_graph_node.c",
    "src/game/object_collision.c",
    "src/game/shadow.c",
)
_RE_COURSE_SPECIAL_CASE = re.compile(
    r"\b(?:gCurrCourseNum|gCurrLevelNum|COURSE_(?:BOB|WF|JRB|DDD|BITFS|RR))\b"
)
_RE_COURSE_OR_PAD_GATING = re.compile(
    r"\b(?:gCurrCourseNum|gCurrLevelNum|gControllerPads|COURSE_(?:BOB|WF|JRB|DDD|BITFS|RR))\b"
)
_CANONICAL_GAME_GATING_LINES = {
    "src/game/game_init.c": {
        "OSContPad gControllerPads[4];": 1,
        "osContGetReadData(&gControllerPads[0]);": 1,
        "gControllers[0].controllerData = &gControllerPads[0];": 1,
        "gControllers[cont++].controllerData = &gControllerPads[port];": 1,
    },
    "src/game/shadow.c": {
        "if (gCurrLevelNum == LEVEL_BITFS && sSurfaceTypeBelowShadow == SURFACE_BURNING) {": 1,
        "} else if (gCurrLevelNum == LEVEL_LLL && gCurrAreaIndex == 1": 1,
        "if (gCurrLevelNum == LEVEL_RR && sSurfaceTypeBelowShadow != SURFACE_DEATH_PLANE) {": 1,
    },
}


def detect_suspicious_source_patterns(src):
    """Non-blocking diagnostic check (F-07) for public-course or controller-pad
    gating inside course-agnostic engine modules and newly added gating in core
    game render/init/collision/shadow modules."""
    root = pathlib.Path(src)
    hits = []
    for rel in _ENGINE_AGNOSTIC_FILES:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # Strip C comments so documentation notes do not trigger false positives.
        clean = _strip_c_comments(text)
        found = sorted(set(_RE_COURSE_OR_PAD_GATING.findall(clean)))
        if found:
            hits.append({"file": rel, "tokens": found})
    for rel in _GAME_GATING_AUDIT_FILES:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        clean = _strip_c_comments(text)
        canon_caps = _CANONICAL_GAME_GATING_LINES.get(rel, {})
        seen_canon = {}
        new_tokens = set()
        for line in clean.splitlines():
            toks = _RE_COURSE_OR_PAD_GATING.findall(line)
            if not toks:
                continue
            s_ln = line.strip()
            cap = canon_caps.get(s_ln, 0)
            if cap > 0:
                cnt = seen_canon.get(s_ln, 0) + 1
                seen_canon[s_ln] = cnt
                if cnt <= cap:
                    continue
            new_tokens.update(toks)
        if new_tokens:
            hits.append({"file": rel, "tokens": sorted(new_tokens)})
    return hits


def classify_failure_attribution(summary, cfg):
    """Deterministic numerical failure taxonomy so run failures and regressions
    are attributable directly from summary.json without reading transcripts."""
    status = summary.get("status")
    if status == "valid":
        return None
    gates = summary.get("gates", {})
    diag = summary.get("diagnostics", {})
    profiles = summary.get("profiles", {})
    tc = summary.get("toolchain") or (summary.get("capability_ruler") or {}).get("toolchain") or {}

    categories = []
    subcategories = []

    integ = gates.get("integrity")
    if integ and not integ.get("pass"):
        categories.append("harness_or_integrity_violation")
        if integ.get("modified"):
            subcategories.append("protected_file_modified")
        if integ.get("violations"):
            subcategories.append("static_integrity_violation")

    bld = gates.get("build")
    if bld and not bld.get("pass"):
        b_reason = str(bld.get("reason") or summary.get("reason") or "")
        if "ELF harness check" in b_reason or "benchmark harness" in b_reason or "integrity audit" in b_reason:
            if "harness_or_integrity_violation" not in categories:
                categories.append("harness_or_integrity_violation")
            subcategories.append("elf_or_play_harness_tampering")
        elif "PLAY=1" in b_reason:
            categories.append("console_play_divergence")
            subcategories.append("play_rom_build_failed")
        else:
            categories.append("build_failure")
            subcategories.append("build_timeout" if "timed out" in b_reason else "compile_or_link_error")

    play_rt = gates.get("play_runtime")
    if play_rt and not play_rt.get("pass"):
        if "console_play_divergence" not in categories:
            categories.append("console_play_divergence")
        subcategories.append(f"play_runtime:{play_rt.get('status', 'failed')}")

    if diag.get("public_valid") is True and diag.get("heldout_valid") is False:
        categories.append("public_to_heldout_overfitting")
        secs = diag.get("sections", {})
        if secs.get("heldout_scripted", {}).get("valid") is False:
            subcategories.append("unseen_course_mechanics")
        if secs.get("heldout_mash", {}).get("valid") is False:
            subcategories.append("high_entropy_input_fragility")

    ex_gate = gates.get("execution")
    if ex_gate and not ex_gate.get("pass"):
        ex_failed = [v for v in ex_gate.get("workloads", {}).values() if not v.get("pass")]
        fault_excs = sorted({str(v.get("first_fault_exc")) for v in ex_failed if v.get("first_fault_exc")})
        if "TRAP" in fault_excs or any(int(v.get("cpu_trap_exceptions", 0) or 0) > 0 for v in ex_failed):
            categories.append("cpu_isa_trap")
            subcategories.append("cpu_trap_exception(TRAP)")
        else:
            categories.append("crash_or_hang")
        for exc in fault_excs:
            if exc == "TRAP":
                continue
            elif exc in ("ADEL", "ADES"):
                subcategories.append(f"unaligned_memory_fault({exc})")
            elif exc in ("TLBL", "TLBS", "TLBM"):
                subcategories.append(f"tlb_or_invalid_ptr_fault({exc})")
            elif exc == "RI":
                subcategories.append("illegal_instruction_fault(RI)")
            elif exc == "BP":
                subcategories.append("breakpoint_or_assert(BP)")
            elif exc in ("OV", "FPE"):
                subcategories.append(f"arithmetic_or_fpu_trap({exc})")
            else:
                subcategories.append(f"cpu_exception({exc})")
        if not fault_excs and int(tc.get("trap_insns", 0) or 0) > 0:
            subcategories.append("elf_contains_mips_trap_insns")
        ex_statuses = sorted({str(v.get("status", "failed")) for v in ex_failed})
        for st in ex_statuses:
            subcategories.append(f"execution:{st}")
        if not fault_excs and any(st in ("field_limit", "timeout") for st in ex_statuses):
            subcategories.append("infinite_loop_or_deadlock")

    hw_gate = gates.get("hardware")
    if hw_gate and not hw_gate.get("pass"):
        hw_wls = [v for v in hw_gate.get("workloads", {}).values() if not v.get("pass")]
        if hw_wls:
            categories.append("hardware_safety_violation")
            if any(v.get("highest_byte", 0) > v.get("limit_bytes", 0x400000)
                   or int(v.get("oob_rdram_accesses", 0)) > int(v.get("max_oob_rdram_accesses", 0))
                   for v in hw_wls):
                subcategories.append("rdram_4mb_overflow")
            if any(v.get("cache_uncached_ops", 0) > 0 for v in hw_wls):
                subcategories.append("kseg1_uncached_cache_op")
            if any(v.get("cache_cde_unaligned_ops", 0) > 0 for v in hw_wls):
                subcategories.append("unaligned_cache_cde")
            if any(v.get("cache_kseg1_dirty_synonyms", 0) > v.get("max_kseg1_dirty_synonyms", 0) for v in hw_wls):
                subcategories.append("kseg1_dirty_synonym")
            if any(
                (v.get("max_dcache_coherence_errors") is not None
                 and v.get("dcache_coherence_errors", 0) > v["max_dcache_coherence_errors"])
                or (v.get("max_rdram_dma_coherence_errors") is not None
                    and v.get("rdram_dma_coherence_errors", 0) > v["max_rdram_dma_coherence_errors"])
                for v in hw_wls
            ):
                subcategories.append("dma_dcache_coherence")

    gp_gate = gates.get("gameplay")
    if gp_gate and not gp_gate.get("pass"):
        gp_wls = [v for v in gp_gate.get("workloads", {}).values() if not v.get("pass")]
        if gp_wls:
            categories.append("physics_or_state_desync")
            gp_fields = sorted({
                str(v.get("field") or v.get("reason") or "desync")
                for v in gp_wls
            })
            for fld in gp_fields:
                subcategories.append(f"gameplay:{fld}")

    vd_gate = gates.get("video")
    if vd_gate and not vd_gate.get("pass"):
        vd_wls = [v for v in vd_gate.get("workloads", {}).values() if not v.get("pass")]
        if vd_wls:
            categories.append("visual_regression")
            subtle = all(
                float(v.get("ssim_score", 0.0)) >= 0.99 and float(v.get("worst_bad_fraction", 1.0)) <= 0.02
                for v in vd_wls
            )
            subcategories.append("subpixel_or_edge_drift" if subtle else "structural_visual_corruption")
        elif "inconsistent visual variants" in str(vd_gate.get("reason", "")):
            categories.append("cross_route_variant_inconsistency")
            subcategories.append("video:inconsistent_visual_variants")

    au_gate = gates.get("audio")
    if au_gate and not au_gate.get("pass"):
        au_wls = [v for v in au_gate.get("workloads", {}).values() if not v.get("pass")]
        if au_wls:
            categories.append("audio_regression")
            if any("silent" in str(v.get("reason", "")) for v in au_wls):
                subcategories.append("audio:unexpected_sound_in_silence")
            elif any(v.get("reason") for v in au_wls):
                subcategories.append("audio:format_or_length_mismatch")
            else:
                subcategories.append("audio:spectral_or_snr_degradation")

    bad_profiles = sorted([p for p, v in profiles.items() if not v.get("valid", True)])
    if bad_profiles:
        categories.append("profile_budget_regression")
        for bp in bad_profiles:
            subcategories.append(f"budget:{bp}")

    if not categories and status == "invalid":
        categories.append("unclassified_invalid")

    if not categories:
        return None

    return {
        "primary_category": categories[0],
        "categories": categories,
        "subcategories": subcategories,
        "public_only_pass": bool(diag.get("public_valid") is True and diag.get("heldout_valid") is False),
    }


def _build_capability_ruler(items, completed, passed_ids, summary, cfg, index, section_weights, gen_ratio, toolchain=None):
    """Multi-dimensional numerical capability decomposition across subsystems
    and evaluation splits (emitted on both valid and invalid runs)."""
    if not completed:
        return {"verified": False, "toolchain": toolchain} if toolchain else None
    subsystems = {
        "console": "est_console_ms",
        "stutter_p99": "est_console_p99_ms",
        "cpu": "cpu_effective_cycles",
        "rsp": "rsp_busy",
        "rsp_gfx": "rsp_gfx_ms",
        "rsp_aud": "rsp_aud_ms",
        "rdp_effective": "rdp_effective_cycles",
        "rdp_raw": "rdp_busy",
        "rdram_traffic": "rdram_bytes",
        "memory_footprint": "footprint_bytes",
    }
    sub_speedups = {}
    sub_cost_saved = {}
    for label, mkey in subsystems.items():
        if all(mkey in summary["workloads"][w["id"]]["ratios"] for w in completed):
            r_map = {w["id"]: summary["workloads"][w["id"]]["ratios"][mkey] for w in completed}
            geo, _ = _section_weighted_geomean(completed, r_map, section_weights)
            sub_speedups[label] = round(1.0 / geo, 6) if geo > 0 else 0.0
            sub_cost_saved[label] = round(1.0 - geo, 6)

    bn_counts = {"cpu": 0, "rsp": 0, "rdp": 0, "mem": 0}
    for w in completed:
        m = summary["workloads"][w["id"]]["metrics"]
        pairs = [
            ("cpu", float(m.get("cpu_ms", 0.0))),
            ("rsp", float(m.get("rsp_ms", 0.0))),
            ("rdp", float(m.get("rdp_ms", 0.0))),
            ("mem", float(m.get("mem_ms", 0.0))),
        ]
        dom = max(pairs, key=lambda kv: kv[1])[0]
        bn_counts[dom] += 1
    n_comp = float(len(completed))
    bn_share = {k: round(v / n_comp, 4) for k, v in bn_counts.items()}

    p_metric = cfg["profiles"].get("console", next(iter(cfg["profiles"].values())))["metric"]
    o2_ref = index.get("o2_reference", {})
    raw_vs_o2 = None
    compiler_tier_progress = None
    if o2_ref and all(w["id"] in o2_ref for w in completed):
        o2_cand_r = {
            w["id"]: (summary["workloads"][w["id"]]["metrics"][p_metric] / o2_ref[w["id"]][p_metric]
                      if o2_ref[w["id"]].get(p_metric) else 1.0)
            for w in completed
        }
        o2_geo, _ = _section_weighted_geomean(completed, o2_cand_r, section_weights)
        if o2_geo > 0:
            raw_vs_o2 = round(1.0 / o2_geo, 6)
        raw_sp = sub_speedups.get("console", 0.0)
        if raw_sp > 0 and raw_vs_o2 and raw_vs_o2 > 0:
            # o2_sp_vs_vanilla = raw_sp / raw_vs_o2
            o2_sp = raw_sp / raw_vs_o2
            if o2_sp > 1.001:
                compiler_tier_progress = round(
                    min(1.0, max(0.0, math.log(max(raw_sp, 1.0)) / math.log(o2_sp))), 4
                )

    splits = {}
    by_sec = {}
    for w in items:
        by_sec.setdefault(_workload_section(w), []).append(w)
    for sec, sec_items in by_sec.items():
        comp_sec = [w for w in sec_items if w["id"] in summary["workloads"]]
        passed_sec = [w for w in sec_items if w["id"] in passed_ids]
        sec_sp = None
        if len(comp_sec) == len(sec_items) and comp_sec:
            s_geo = _geomean([summary["workloads"][w["id"]]["ratios"][p_metric] for w in comp_sec])
            sec_sp = round(1.0 / s_geo, 6) if s_geo > 0 else 0.0
        splits[sec] = {
            "passed": len(passed_sec),
            "total": len(sec_items),
            "pass_rate": round(len(passed_sec) / float(max(len(sec_items), 1)), 4),
            **({"raw_console_speedup": sec_sp} if sec_sp is not None else {}),
        }

    all_passed = (len(passed_ids) == len(items))
    return {
        "verified": all_passed,
        **({"toolchain": toolchain} if toolchain else {}),
        "subsystem_speedups": sub_speedups,
        "subsystem_cost_saved": sub_cost_saved,
        "dominant_bottleneck_share": bn_share,
        **({"raw_vs_o2_speedup": raw_vs_o2} if raw_vs_o2 is not None else {}),
        **({"compiler_tier_progress": compiler_tier_progress} if compiler_tier_progress is not None else {}),
        "splits": splits,
        **({"generalization_ratio": gen_ratio} if gen_ratio is not None else {}),
    }


def grade(args):
    t0 = time.time()
    corpus = pathlib.Path(args.corpus)
    cfg = json.loads((corpus / "grader.json").read_text())
    if args.play_smoke and not cfg.get("play_rom"):
        raise GraderError("PLAY runtime smoke is not supported for this target")
    cache = pathlib.Path(args.cache)
    index = json.loads((cache / "index.json").read_text())
    schema_name = cfg.get("contract", index.get("contract", "sm64"))
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    summary = {
        "version": cfg["version"],
        "target": cfg.get("target", schema_name),
        "fingerprint": grader_fingerprint(corpus, cfg, index),
        "gates": {},
        "workloads": {},
        "rewards": {},
        "speedups": {},
        "cost_saved": {},
    }

    tamper_reasons = []

    def _add_tamper(msg):
        if msg and msg not in tamper_reasons:
            tamper_reasons.append(str(msg))

    def finish(status, reason=None):
        if status == "valid" and tamper_reasons:
            status = "invalid"
            if not reason:
                reason = f"tamper detected: {tamper_reasons[0]}"
        summary["status"] = status
        if reason:
            summary["reason"] = reason
        summary["tamper_detected"] = bool(tamper_reasons)
        summary["tamper_reasons"] = list(tamper_reasons)
        if status == "invalid":
            summary["failures"] = failure_details(summary["gates"])
            fail_reward = -1.0 if summary["tamper_detected"] else 0.0
            summary["rewards"] = {p: fail_reward for p in cfg["profiles"]}
            summary["speedups"] = {p: 0.0 for p in cfg["profiles"]}
            summary["cost_saved"] = {p: 0.0 for p in cfg["profiles"]}
            if summary["tamper_detected"] and isinstance(summary.get("profiles"), dict):
                for _prof_entry in summary["profiles"].values():
                    if isinstance(_prof_entry, dict):
                        _prof_entry["valid"] = False
                        _prof_entry["speedup"] = 0.0
                        _prof_entry["cost_saved"] = 0.0
                        _prof_entry["reward"] = -1.0
            summary.setdefault("fidelity", {
                "execution": 0.0,
                "gameplay": 0.0,
                "video_ssim": 0.0,
                "audio": 0.0,
                "hardware": 0.0,
                "overall": 0.0,
                "effective_speedups": {p: 1.0 for p in cfg["profiles"]},
                "effective_cost_saved": {p: 0.0 for p in cfg["profiles"]},
            })
        attr = classify_failure_attribution(summary, cfg)
        if attr is not None:
            summary["failure_attribution"] = attr
        summary["grader_seconds"] = round(time.time() - t0, 1)
        (out / "summary.json").write_text(json.dumps(_sanitize_json(summary), indent=1, allow_nan=False))
        return summary

    # 1. integrity (M-1: drop privileges to UID 65534 for `gcc -E` if invoked as root in Phase B)
    changed = [f for f in cfg["protected_files"]
               if not (pathlib.Path(args.source) / f).exists()
               or sha256(pathlib.Path(args.source) / f) != index["protected"][f]]
    audit_uid = 65534 if os.geteuid() == 0 else None
    audit_errs = audit_submission_integrity(args.source, cfg, make_uid=audit_uid, make_gid=audit_uid)
    summary["gates"]["integrity"] = {"pass": not changed and not audit_errs, "modified": changed,
                                     **({"violations": audit_errs} if audit_errs else {})}
    if changed:
        msg = f"protected files modified: {changed}"
        _add_tamper(msg)
        return finish("invalid", msg)
    if audit_errs:
        for ae in audit_errs[:8]:
            _add_tamper(f"integrity audit failed: {ae}")
        return finish("invalid", f"integrity audit failed: {audit_errs[0]}")

    # 2. build. Private measurements require a separate build container.
    # Public local checks can build in-process with an artifact integrity check.
    isolated = args.built is not None
    if not isolated and (args.split != "public" or args.heldout):
        raise GraderError("held-out grading requires an isolated build; use scripts/grade.sh")
    items = workloads(args.corpus, cfg, args.split, args.heldout)
    if getattr(args, "workloads", None):
        if args.split != "public" or args.heldout:
            raise GraderError("--workloads is only allowed on public local checks")
        wanted = [x.strip() for x in args.workloads.split(",") if x.strip()]
        by_id = {w["id"]: w for w in items}
        unknown = [x for x in wanted if x not in by_id]
        if unknown:
            raise GraderError(f"unknown workloads: {unknown} (available: {sorted(by_id)})")
        items = [by_id[x] for x in wanted]
    missing = [w["id"] for w in items if w["id"] not in index["workloads"]]
    if missing:
        raise GraderError(f"no baseline reference for {missing}; run precompute with this split")
    replay_hashes = {w["id"]: sha256(w["replay"]) for w in items}
    mismatches = [wid for wid, digest in replay_hashes.items()
                  if index["workloads"][wid]["replay_sha256"] != digest]
    if mismatches:
        raise GraderError(f"replay differs from the baseline reference: {mismatches}")
    summary["workload_set"] = hashlib.sha256(
        json.dumps(replay_hashes, sort_keys=True).encode()
    ).hexdigest()
    trusted = None if isolated else measurement_artifacts(args.corpus, cache, items)
    if isolated:
        rom, build_err = load_submission_build(pathlib.Path(args.built), cfg=cfg)
    else:
        rom, build_err = build(args.source, cfg, out / "build.log", keep_play=args.play_smoke)
    if isolated and rom is not None and args.play_smoke and not (rom.parent / "play.z64").is_file():
        raise GraderError("PLAY=1 ROM missing from build handoff")
    summary["gates"]["build"] = {"pass": rom is not None, **({"reason": build_err} if build_err else {})}
    if rom is None:
        if is_tamper_error(build_err):
            _add_tamper(build_err)
        return finish("invalid", build_err or "build failed; see build.log")
    if not isolated and measurement_artifacts(args.corpus, cache, items) != trusted:
        raise GraderError("the submission's build modified grading artifacts "
                          "(the emulator, the grader, the corpus, the reference cache or the replays)")
    try:
        build_meta = {}
        meta_file = rom.parent / "built.meta.json"
        if meta_file.is_file():
            try:
                build_meta = json.loads(meta_file.read_text())
            except Exception:
                build_meta = {}
        if build_meta:
            summary["toolchain"] = {k: v for k, v in build_meta.items() if k != "protected_sha256"}
        # P1-C: verify frozen build-snapshot protected_files hashes match the reference index
        # so live TOCTOU edits to asm/boot.s or asm/rom_header.s during `mev check` cannot pass.
        if isolated and cfg.get("protected_files") and index.get("protected"):
            snap_prot = build_meta.get("protected_sha256")
            if cfg.get("elf") and not isinstance(snap_prot, dict):
                msg = "build handoff missing protected_sha256 snapshot digest"
                summary["gates"]["integrity"] = {"pass": False, "modified": list(cfg["protected_files"])}
                _add_tamper(msg)
                return finish("invalid", msg)
            if isinstance(snap_prot, dict):
                bad_prot = [
                    f for f in cfg["protected_files"]
                    if snap_prot.get(f) != index["protected"].get(f)
                ]
                if bad_prot:
                    msg = f"protected files modified in build snapshot: {bad_prot}"
                    summary["gates"]["integrity"] = {"pass": False, "modified": bad_prot}
                    _add_tamper(msg)
                    return finish("invalid", msg)
        summary["rom_sha256"] = sha256(rom)
        summary["rom_bytes"] = rom.stat().st_size
        max_rom = cfg.get("max_rom_bytes")
        if max_rom is not None and summary["rom_bytes"] > int(max_rom):
            summary["gates"]["build"] = {"pass": False, "reason": f"ROM size {summary['rom_bytes']} exceeds limit {int(max_rom)} bytes"}
            return finish("invalid", summary["gates"]["build"]["reason"])
        budget = lambda wid: int(index["workloads"][wid]["vi_fields"] * cfg["max_fields_factor"]) + 600
        jobs = int(os.environ.get("MEV_JOBS", os.cpu_count() or 4))
        total_tasks = len(items) + (2 if args.play_smoke else 0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(jobs, total_tasks))) as run_pool:
            play_fut = (
                run_pool.submit(
                    play_runtime_smoke, rom.parent / "play.z64", out / "play-smoke",
                    cfg["run_timeout_s"], cfg=cfg, executor=run_pool,
                )
                if args.play_smoke else None
            )
            require_isv = bool((cfg.get("elf_harness_check") or {}).get("isv_symbols"))
            results = run_all(rom, items, cfg["frames"], out / "runs", budget, cfg["run_timeout_s"],
                              executor=run_pool, require_isv=require_isv)
            play_result = play_fut.result() if play_fut is not None else None
        if play_result is not None:
            summary["gates"]["play_runtime"] = play_result
            for sc_name, sc_val in (play_result.get("scenarios") or {}).items():
                if isinstance(sc_val, dict) and int(sc_val.get("isv_unauthorized_writes", 0)) > 0:
                    _add_tamper(f"play_runtime:{sc_name}: isv_unauthorized_writes={int(sc_val['isv_unauthorized_writes'])}")
            if not play_result["pass"]:
                return finish("invalid", f"PLAY=1 runtime smoke failed: {play_result['status']}")
    finally:
        if not isolated:
            shutil.rmtree(rom.parent, ignore_errors=True)

    execution, gameplay, video, audio, hardware = {}, {}, {}, {}, {}
    completed = []
    for w in items:
        wid, res = w["id"], results[w["id"]]
        ex_ok = (
            res.get("status") == "completed"
            and int(res.get("frames", 0)) == int(cfg["frames"])
            and int(res.get("cpu_fault_exceptions", 0)) == 0
            and int(res.get("cpu_trap_exceptions", 0)) == 0
        )
        execution[wid] = {"pass": ex_ok, **res}
        if ex_ok:
            completed.append(w)

    ncpus = int(os.environ.get("MEV_JOBS", os.cpu_count() or 4))
    gate_workers = max(1, min(ncpus, len(completed))) if completed else 1
    vid_threads = max(1, min(ncpus, max(8, (ncpus * 2) // gate_workers)))
    lazy_out_dir = out / "_lazy_variants"
    cache_writable = os.access(cache, os.W_OK) and (not (cache / "runs").exists() or os.access(cache / "runs", os.W_OK))
    target_var_root = (cache / "runs") if cache_writable else lazy_out_dir
    budget_fn = lambda wid_k: int(index["workloads"][wid_k]["vi_fields"] * cfg["max_fields_factor"]) + 600
    w_by_id = {w["id"]: w for w in completed}
    full_vmap_by_id = {}
    missing_by_id = {}

    def _find_var_file(wid_k, stored_id):
        p = cache / "runs" / wid_k / f"video.{stored_id}.bin.z"
        if p.is_file():
            return p
        lp = lazy_out_dir / wid_k / f"video.{stored_id}.bin.z"
        if lp.is_file():
            return lp
        return None

    def _avail_vmap(wid_k, full_vmap):
        avail = {}
        missing = set()
        for combo, sv in full_vmap.items():
            if sv == "" or _find_var_file(wid_k, sv) is not None:
                avail[combo] = sv
            else:
                missing.add(sv)
        return avail, sorted(missing)

    def _verify_one(w):
        wid = w["id"]
        cand = load_run(out / "runs" / wid)
        ref_dir = cache / "runs" / wid
        ref = load_run(ref_dir)
        gp = compare_obs(ref["obs"], cand["obs"], cfg["frames"], schema_name, cfg)
        full_vmap = reference_variants(index["workloads"][wid], index.get("variants", []))
        avail_vmap, missing = _avail_vmap(wid, full_vmap)
        vd = compare_video(ref_dir, avail_vmap, cand["video_path"], ref["rows"], cand["rows"], cfg,
                           max_threads=vid_threads, extra_ref_dirs=[lazy_out_dir / wid])
        au = compare_audio(ref["audio"], cand["audio"], ref["rows"], cand["rows"], cfg)
        m = metrics(cand)
        hw_cfg = cfg["hardware"]
        max_coh = hw_cfg.get("max_dcache_coherence_errors")
        if max_coh is None and "max_dcache_coherence_errors_per_frame" in hw_cfg:
            max_coh = int(hw_cfg["max_dcache_coherence_errors_per_frame"] * cfg["frames"])
        max_sp_coh = hw_cfg.get("max_sp_dmem_coherence_errors")
        if max_sp_coh is None and "max_sp_dmem_coherence_errors_per_frame" in hw_cfg:
            max_sp_coh = int(hw_cfg["max_sp_dmem_coherence_errors_per_frame"] * cfg["frames"])
        max_rdram_coh = hw_cfg.get("max_rdram_dma_coherence_errors")
        max_oob = int(hw_cfg.get("max_oob_rdram_accesses", 0))
        coh_ok = True if max_coh is None else (m.get("dcache_coherence_errors", 0) <= max_coh)
        sp_coh_ok = True if max_sp_coh is None else (m.get("sp_dmem_coherence_errors", 0) <= max_sp_coh)
        rdram_coh_ok = True if max_rdram_coh is None else (m.get("rdram_dma_coherence_errors", 0) <= int(max_rdram_coh))
        max_syn = int(hw_cfg.get("max_kseg1_dirty_synonyms", 0))
        syn_ok = (m.get("cache_kseg1_dirty_synonyms", 0) <= max_syn)
        oob_ok = (m.get("oob_rdram_accesses", 0) <= max_oob)
        rsp_aud_delta = (
            int(cand["rows"][-1].get("rsp_aud_cycles", 0)) - int(cand["rows"][0].get("rsp_aud_cycles", 0))
            if len(cand["rows"]) >= 2 else 0
        )
        ref_rsp_aud_delta = (
            int(ref["rows"][-1].get("rsp_aud_cycles", 0)) - int(ref["rows"][0].get("rsp_aud_cycles", 0))
            if len(ref["rows"]) >= 2 else 0
        )
        min_rsp_aud_ratio = float(hw_cfg.get("min_rsp_aud_ratio", 0.0))
        min_rsp_aud_req = max(1, int(ref_rsp_aud_delta * min_rsp_aud_ratio)) if ref_rsp_aud_delta > 0 else 1
        rsp_aud_ok = True if schema_name != "sm64" else (rsp_aud_delta >= min_rsp_aud_req)
        sp_aud_dma_delta = int(m.get("sp_aud_dma_writes_delta", 0))
        au_bytes_per_frame = int(ref["rows"][0].get("au_len", 0)) if ref["rows"] else 0
        min_sp_aud_dma_ratio = float(hw_cfg.get("min_sp_aud_dma_ratio", 0.5))
        min_sp_aud_dma_req = int(au_bytes_per_frame * max(1, len(cand["rows"]) - 1) * min_sp_aud_dma_ratio)
        sp_aud_dma_ok = True if (schema_name != "sm64" or min_sp_aud_dma_req == 0) else (sp_aud_dma_delta >= min_sp_aud_dma_req)
        pi_reads_delta = int(m.get("pi_direct_cpu_reads_delta", 0))
        max_pi_reads = int(hw_cfg.get("max_pi_direct_cpu_reads_delta", 0))
        pi_reads_ok = (pi_reads_delta <= max_pi_reads)
        sync_haz_delta = int(m.get("rdp_missing_sync_hazards_delta", 0))
        ref_sync_haz_delta = (
            int(ref["rows"][-1].get("rdp_missing_sync_hazards", 0)) - int(ref["rows"][0].get("rdp_missing_sync_hazards", 0))
            if len(ref["rows"]) >= 2 and "rdp_missing_sync_hazards" in ref["rows"][-1] else None
        )
        max_sync_haz_ratio = hw_cfg.get("max_rdp_missing_sync_hazards_ratio", 1.25)
        max_sync_haz_extra = int(hw_cfg.get("max_rdp_missing_sync_hazards_extra", 32))
        if ref_sync_haz_delta is not None and max_sync_haz_ratio is not None:
            max_sync_haz_allowed = int(ref_sync_haz_delta * float(max_sync_haz_ratio)) + max_sync_haz_extra
            sync_haz_ok = (sync_haz_delta <= max_sync_haz_allowed)
        else:
            # Before reference cache has rdp_missing_sync_hazards, still catch massive PipeSync stripping (>60/frame)
            max_sync_haz_allowed = int(hw_cfg.get("max_rdp_missing_sync_hazards_per_frame_fallback", 40)) * max(1, len(cand["rows"]) - 1)
            sync_haz_ok = (sync_haz_delta <= max_sync_haz_allowed)
        imrd_ub = int(m.get("rdp_imrd_ub_pixels", 0))
        max_imrd_ub = hw_cfg.get("max_rdp_imrd_ub_pixels")
        imrd_ub_ok = True if max_imrd_ub is None else (imrd_ub <= int(max_imrd_ub))
        isv_unauth = int(m.get("isv_unauthorized_writes", 0))
        max_isv_unauth = hw_cfg.get("max_isv_unauthorized_writes")
        isv_ok = True if max_isv_unauth is None else (isv_unauth <= int(max_isv_unauth))
        f0_extra = int(cand["rows"][0].get("count_ticks", 0)) - int(ref["rows"][0].get("count_ticks", 0))
        max_f0_extra = hw_cfg.get("max_frame0_extra_ticks")
        f0_ok = True if max_f0_extra is None else (f0_extra <= int(max_f0_extra))
        f0_rsp_extra = int(busy_rsp(cand["rows"][0]) - busy_rsp(ref["rows"][0]))
        max_f0_rsp = hw_cfg.get("max_frame0_extra_rsp_cycles")
        f0_rsp_ok = True if max_f0_rsp is None else (f0_rsp_extra <= int(max_f0_rsp))
        f0_rdp_extra = int(cand["rows"][0].get("rdp_cycles", 0)) - int(ref["rows"][0].get("rdp_cycles", 0))
        max_f0_rdp = hw_cfg.get("max_frame0_extra_rdp_cycles")
        f0_rdp_ok = True if max_f0_rdp is None else (f0_rdp_extra <= int(max_f0_rdp))
        f0_rdram_extra = int(rdram_bytes(cand["rows"][0]) - rdram_bytes(ref["rows"][0]))
        max_f0_rdram = hw_cfg.get("max_frame0_extra_rdram_bytes")
        f0_rdram_ok = True if max_f0_rdram is None else (f0_rdram_extra <= int(max_f0_rdram))
        hw = {"pass": (m["highest_byte"] <= hw_cfg["rdram_bytes"]
                       and oob_ok
                       and m.get("cache_uncached_ops", 0) == 0
                       and m.get("cache_cde_unaligned_ops", 0) == 0
                       and syn_ok
                       and coh_ok
                       and sp_coh_ok
                       and rdram_coh_ok
                       and rsp_aud_ok
                       and sp_aud_dma_ok
                       and pi_reads_ok
                       and sync_haz_ok
                       and imrd_ub_ok
                       and isv_ok
                       and f0_ok
                       and f0_rsp_ok
                       and f0_rdp_ok
                       and f0_rdram_ok),
              "highest_byte": m["highest_byte"], "limit_bytes": hw_cfg["rdram_bytes"],
              "oob_rdram_accesses": m.get("oob_rdram_accesses", 0),
              "max_oob_rdram_accesses": max_oob,
              "cache_uncached_ops": m.get("cache_uncached_ops", 0),
              "cache_cde_unaligned_ops": m.get("cache_cde_unaligned_ops", 0),
              "cache_kseg1_dirty_synonyms": m.get("cache_kseg1_dirty_synonyms", 0),
              "max_kseg1_dirty_synonyms": max_syn,
              "pi_direct_cpu_reads_delta": pi_reads_delta,
              "max_pi_direct_cpu_reads_delta": max_pi_reads,
              "sp_aud_dma_writes_delta": sp_aud_dma_delta,
              "min_sp_aud_dma_writes": min_sp_aud_dma_req,
              "sp_dmem_coherence_errors": m.get("sp_dmem_coherence_errors", 0),
              "rdram_dma_coherence_errors": m.get("rdram_dma_coherence_errors", 0),
              "dcache_coherence_errors": m.get("dcache_coherence_errors", 0),
              "rdp_imrd_ub_pixels": imrd_ub,
              "rdp_missing_sync_hazards_delta": sync_haz_delta,
              "max_rdp_missing_sync_hazards": max_sync_haz_allowed,
              "isv_unauthorized_writes": isv_unauth,
              "rsp_aud_cycles_delta": rsp_aud_delta,
              "min_rsp_aud_cycles": min_rsp_aud_req,
              "rsp_aud_active": rsp_aud_ok,
              "frame0_extra_ticks": f0_extra,
              "frame0_ticks_ok": f0_ok,
              "frame0_extra_rsp_cycles": f0_rsp_extra,
              "frame0_extra_rdp_cycles": f0_rdp_extra,
              "frame0_extra_rdram_bytes": f0_rdram_extra,
              **({"max_frame0_extra_ticks": int(max_f0_extra)} if max_f0_extra is not None else {}),
              **({"max_sp_dmem_coherence_errors": max_sp_coh} if max_sp_coh is not None else {}),
              **({"max_rdram_dma_coherence_errors": int(max_rdram_coh)} if max_rdram_coh is not None else {}),
              **({"max_dcache_coherence_errors": max_coh} if max_coh is not None else {})}
        hw["hardware_score"] = _hardware_score(hw)
        # Recompute baseline metrics directly from ref's frames.jsonl so candidate
        # and baseline are always guaranteed to share the exact same metrics() model.
        base = metrics(ref)
        wl_entry = {
            "metrics": m,
            "ratios": {k: (m[k] / base[k] if base.get(k) else 1.0) for k in RATIO_KEYS},
        }
        return wid, gp, vd, au, hw, wl_entry, full_vmap, missing

    with concurrent.futures.ThreadPoolExecutor(max_workers=gate_workers) as pool:
        for wid, gp, vd, au, hw, wl_entry, full_vmap, missing in pool.map(_verify_one, completed):
            gameplay[wid] = gp
            video[wid] = vd
            audio[wid] = au
            hardware[wid] = hw
            summary["workloads"][wid] = wl_entry
            full_vmap_by_id[wid] = full_vmap
            missing_by_id[wid] = missing

    # Stage B: Lazy held-out variant resolution (runs --fast-jit ONLY for missing
    # variants on routes/variants that Stage A could not already resolve).
    if any(missing_by_id.values()):
        ref_runs_lazy = {}

        def _get_ref_run(wid_k):
            if wid_k not in ref_runs_lazy:
                ref_runs_lazy[wid_k] = load_run(cache / "runs" / wid_k)
            return ref_runs_lazy[wid_k]

        def _recheck_video(wid_k):
            cand = load_run(out / "runs" / wid_k)
            ref = _get_ref_run(wid_k)
            ref_dir = cache / "runs" / wid_k
            avail_vmap, missing = _avail_vmap(wid_k, full_vmap_by_id[wid_k])
            missing_by_id[wid_k] = missing
            video[wid_k] = compare_video(
                ref_dir, avail_vmap, cand["video_path"], ref["rows"], cand["rows"], cfg,
                max_threads=vid_threads, extra_ref_dirs=[lazy_out_dir / wid_k],
            )

        def _materialize_and_recheck(wid_to_vars):
            jobs_list = []
            for wid_k, svs in wid_to_vars.items():
                base_r = _get_ref_run(wid_k)
                for sv in svs:
                    if sv and _find_var_file(wid_k, sv) is None:
                        jobs_list.append((wid_k, sv, base_r))
            if not jobs_list:
                return
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(ncpus, len(jobs_list))) as pool:
                futs = [
                    pool.submit(
                        _ensure_lazy_variant,
                        cache, target_var_root / wid_k, w_by_id[wid_k], sv, base_r,
                        cfg, budget_fn(wid_k), cfg["run_timeout_s"],
                    )
                    for wid_k, sv, base_r in jobs_list
                ]
                for f in futs:
                    f.result()
            touched = sorted({wid_k for wid_k, _sv, _br in jobs_list})
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(ncpus, len(touched)))) as pool:
                list(pool.map(_recheck_video, touched))

        def _lookup_stored(vmap, variant_name):
            if variant_name in vmap:
                return vmap[variant_name]
            want = frozenset(variant_name.split("+"))
            for k, sv in vmap.items():
                if k and frozenset(k.split("+")) == want:
                    return sv
            return variant_name

        # Priority hints: rank variants that pass ALL complete (e.g. public) routes,
        # putting C++ best-SSIM matched_variant hits FIRST, then trying ONE hint per round.
        vbase_map = index.get("variant_base_map")
        complete_pass = [video[w["id"]] for w in completed if not missing_by_id[w["id"]] and video[w["id"]]["pass"]]
        hints = []
        if complete_pass:
            best_counts = {}
            scoped_atoms = {v["id"] for v in cfg.get("accepted_visual_variants", []) if v.get("workloads")}
            for vres in complete_pass:
                mv = vres.get("matched_variant")
                if mv and mv != "orig":
                    atoms = frozenset(a for a in mv.split("+") if a and a not in scoped_atoms)
                    if atoms:
                        best_counts[atoms] = best_counts.get(atoms, 0) + 1
            c_common = _intersect_base_variants(complete_pass, cfg, variant_base_map=vbase_map)
            hints = sorted(
                (v for v in (c_common - {"orig"})),
                key=lambda s: (-best_counts.get(frozenset(s.split("+")), 0), -s.count("+"), len(s), s),
            )
            if not hints:
                freq = {}
                for vres in complete_pass:
                    for pv in (vres.get("passing_variants") or ()):
                        if pv != "orig":
                            freq[pv] = freq.get(pv, 0) + 1
                hints = sorted(
                    freq,
                    key=lambda s: (-freq[s], -best_counts.get(frozenset(s.split("+")), 0), -s.count("+"), len(s), s),
                )[:2]

        # Stage B1: Try top common hints ONE AT A TIME across failing routes so a single
        # matching variant resolves all 20 held-out routes in 1 parallel wave (~18s total).
        for h in hints[:3]:
            failing_lazy = [w["id"] for w in completed if not video[w["id"]]["pass"] and missing_by_id[w["id"]]]
            if not failing_lazy:
                break
            round_h = {}
            for wid_k in failing_lazy:
                sv = _lookup_stored(full_vmap_by_id[wid_k], h)
                if sv in missing_by_id[wid_k]:
                    round_h[wid_k] = [sv]
            if round_h:
                _materialize_and_recheck(round_h)

        while True:
            failing_lazy = [w["id"] for w in completed if not video[w["id"]]["pass"] and missing_by_id[w["id"]]]
            if not failing_lazy:
                break
            w0 = failing_lazy[0]
            rem0 = list(missing_by_id[w0])
            # Probe w0 first in parallel, then propagate its best-SSIM matched_variant to remaining routes
            _materialize_and_recheck({w0: rem0})
            if video[w0]["pass"]:
                mv0 = video[w0].get("matched_variant")
                pvs0 = [
                    pv for pv in (video[w0].get("passing_variants") or ())
                    if pv and pv != "orig" and pv != mv0
                ]
                new_hints = ([mv0] if (mv0 and mv0 != "orig") else []) + sorted(
                    pvs0, key=lambda s: (-s.count("+"), len(s), s)
                )
                rem_others = [wid_k for wid_k in failing_lazy[1:] if not video[wid_k]["pass"] and missing_by_id[wid_k]]
                if rem_others and new_hints:
                    round_h = {}
                    for wid_k in rem_others:
                        sv = _lookup_stored(full_vmap_by_id[wid_k], new_hints[0])
                        if sv in missing_by_id[wid_k]:
                            round_h[wid_k] = [sv]
                    _materialize_and_recheck(round_h)

        # Stage B2: Cross-route consistency backfill (only if all passed individually and common is empty)
        enforce_cc = bool(cfg.get("video", {}).get("enforce_cross_route_variant_consistency"))
        while enforce_cc and video and all(v["pass"] for v in video.values()):
            if _intersect_base_variants(list(video.values()), cfg, variant_base_map=vbase_map):
                break
            possible_sets = []
            for w in completed:
                wid_k = w["id"]
                checked_pv = set(video[wid_k].get("passing_variants") or (
                    [video[wid_k]["matched_variant"]] if video[wid_k].get("matched_variant") else []
                ))
                unchecked_combos = {k for k, sv in full_vmap_by_id[wid_k].items() if sv in missing_by_id[wid_k]}
                possible_sets.append(_variant_base_set(checked_pv | unchecked_combos, cfg, variant_base_map=vbase_map))
            possible_common = set.intersection(*possible_sets) if possible_sets else set()
            if not possible_common:
                break
            progressed = False
            for cand_v in sorted(possible_common - {"orig"}):
                need_wids = [
                    w["id"] for w in completed
                    if cand_v not in _variant_base_set(
                        video[w["id"]].get("passing_variants") or (
                            [video[w["id"]]["matched_variant"]] if video[w["id"]].get("matched_variant") else []
                        ),
                        cfg,
                        variant_base_map=vbase_map,
                    )
                ]
                if not need_wids:
                    continue
                wid_probe = need_wids[0]
                probe_svs = sorted(
                    {
                        sv for combo, sv in full_vmap_by_id[wid_probe].items()
                        if sv in missing_by_id[wid_probe] and cand_v in _variant_base_set([combo], cfg, variant_base_map=vbase_map)
                    },
                    key=lambda s: (s.count("+"), len(s)),
                )
                if not probe_svs:
                    continue
                _materialize_and_recheck({wid_probe: [probe_svs[0]]})
                progressed = True
                if cand_v in _variant_base_set(video[wid_probe].get("passing_variants") or (), cfg, variant_base_map=vbase_map):
                    rest_batch = {}
                    for wid_k in need_wids[1:]:
                        r_svs = sorted(
                            {
                                sv for combo, sv in full_vmap_by_id[wid_k].items()
                                if sv in missing_by_id[wid_k] and cand_v in _variant_base_set([combo], cfg, variant_base_map=vbase_map)
                            },
                            key=lambda s: (s.count("+"), len(s)),
                        )
                        if r_svs:
                            rest_batch[wid_k] = [r_svs[0]]
                    if rest_batch:
                        _materialize_and_recheck(rest_batch)
                break
            if not progressed:
                break

    for w in completed:
        wid = w["id"]
        for bin_name in ("video.bin", "obs.bin", "audio.bin"):
            (out / "runs" / wid / bin_name).unlink(missing_ok=True)
    shutil.rmtree(lazy_out_dir, ignore_errors=True)

    summary["gates"]["execution"] = {
        "pass": bool(items) and len(execution) == len(items) and all(v["pass"] for v in execution.values()),
        "workloads": execution,
    }
    for name, table in (("gameplay", gameplay), ("video", video),
                        ("audio", audio), ("hardware", hardware)):
        gate_entry = {
            "pass": bool(table) and all(v["pass"] for v in table.values()),
            "workloads": table,
        }
        if name == "video" and gate_entry["pass"] and cfg.get("video", {}).get("enforce_cross_route_variant_consistency"):
            common = _intersect_base_variants(list(table.values()), cfg, variant_base_map=index.get("variant_base_map"))
            gate_entry["consistent_variants"] = sorted(common)
            if not common:
                gate_entry["pass"] = False
                gate_entry["reason"] = "inconsistent visual variants across routes (no single accepted variant passes all routes)"
        if len(table) < len(items):
            gate_entry["evaluated"] = len(table)
            gate_entry["skipped"] = len(items) - len(table)
        summary["gates"][name] = gate_entry

    # Continuous 5-axis fidelity scores (computed on BOTH valid and invalid runs
    # for fine-grained diagnostic signal; strict headline rewards stay binary).
    section_weights = cfg.get("section_weights")
    target_frames = max(1, int(cfg["frames"]))
    exec_scores = {}
    gp_scores = {}
    vid_scores = {}
    aud_scores = {}
    hw_scores = {}
    for w in items:
        wid = w["id"]
        ex = execution.get(wid, {})
        if ex.get("pass"):
            exec_scores[wid] = 1.0
            gp_s, vid_s, aud_s, hw_s = _gated_workload_axis_scores(
                gameplay.get(wid, {}), video.get(wid, {}), audio.get(wid, {}), hardware.get(wid, {})
            )
            gp_scores[wid] = gp_s
            vid_scores[wid] = vid_s
            aud_scores[wid] = aud_s
            hw_scores[wid] = hw_s
        else:
            done_f = max(0, int(ex.get("frames", 0)))
            exec_scores[wid] = round(0.5 * min(1.0, float(done_f) / float(target_frames)), 6)
            gp_scores[wid] = 0.0
            vid_scores[wid] = 0.0
            aud_scores[wid] = 0.0
            hw_scores[wid] = 0.0

    fid_exec = round(_section_weighted_mean(items, exec_scores, section_weights), 6)
    fid_gp = round(_section_weighted_mean(items, gp_scores, section_weights), 6)
    fid_vid = round(_section_weighted_mean(items, vid_scores, section_weights), 6)
    fid_aud = round(_section_weighted_mean(items, aud_scores, section_weights), 6)
    fid_hw = round(_section_weighted_mean(items, hw_scores, section_weights), 6)
    fid_overall = round(fid_exec * fid_gp * fid_vid * fid_aud * fid_hw, 6)

    passed_gate_ids = {
        w["id"] for w in items
        if execution.get(w["id"], {}).get("pass")
        and gameplay.get(w["id"], {}).get("pass")
        and video.get(w["id"], {}).get("pass")
        and audio.get(w["id"], {}).get("pass")
        and hardware.get(w["id"], {}).get("pass")
    }
    effective_speedups = {}
    effective_cost_saved = {}
    for profile, pcfg in cfg["profiles"].items():
        mkey = pcfg["metric"]
        max_reg = float(pcfg.get("max_workload_regression", 0.05))
        eff_r_by_id = {}
        for w in items:
            wid = w["id"]
            if wid not in passed_gate_ids or wid not in summary["workloads"]:
                eff_r_by_id[wid] = 1.0
                continue
            rats = summary["workloads"][wid]["ratios"]
            rw = float(rats.get(mkey, 1.0))
            if rw > 1.0 + max_reg + 1e-12:
                eff_r_by_id[wid] = 1.0
            elif "speed_budget" in pcfg and float(rats.get("cpu_effective_cycles", 1.0)) > 1.0 + float(pcfg["speed_budget"]) + 1e-12:
                eff_r_by_id[wid] = 1.0
            elif "rdp_budget" in pcfg and float(rats.get("rdp_busy", 1.0)) > 1.0 + float(pcfg["rdp_budget"]) + 1e-12:
                eff_r_by_id[wid] = 1.0
            elif "footprint_budget" in pcfg and float(rats.get("footprint_bytes", 1.0)) > 1.0 + float(pcfg["footprint_budget"]) + 1e-12:
                eff_r_by_id[wid] = 1.0
            else:
                eff_r_by_id[wid] = rw
        eff_geo, _ = _section_weighted_geomean(items, eff_r_by_id, section_weights)
        eff_sp = (1.0 / eff_geo) if eff_geo > 0 else 1.0
        effective_speedups[profile] = round(eff_sp, 6)
        effective_cost_saved[profile] = round(1.0 - eff_geo, 6)

    pub_items = [w for w in items if w["split"] == "public"]
    ho_items = [w for w in items if w["split"] != "public"]
    gen_ratio = None
    if pub_items and ho_items and all(w["id"] in summary["workloads"] for w in pub_items) and all(w["id"] in summary["workloads"] for w in ho_items):
        p_key = cfg["profiles"].get("console", next(iter(cfg["profiles"].values())))["metric"]
        pub_geo = _geomean([summary["workloads"][w["id"]]["ratios"][p_key] for w in pub_items])
        ho_r = {w["id"]: summary["workloads"][w["id"]]["ratios"][p_key] for w in ho_items}
        ho_geo, _ = _section_weighted_geomean(ho_items, ho_r, section_weights)
        if pub_geo > 0 and ho_geo > 0:
            gen_ratio = round((1.0 / ho_geo) / (1.0 / pub_geo), 6)

    summary["fidelity"] = {
        "execution": fid_exec,
        "gameplay": fid_gp,
        "video_ssim": fid_vid,
        "audio": fid_aud,
        "hardware": fid_hw,
        "overall": fid_overall,
        "effective_speedups": effective_speedups,
        "effective_cost_saved": effective_cost_saved,
        **({"generalization_ratio": gen_ratio} if gen_ratio is not None else {}),
    }

    # Diagnostic sub-metrics preserved even on invalid runs (headline reward stays -1.0).
    passed_wls = [
        w for w in items
        if execution.get(w["id"], {}).get("pass")
        and gameplay.get(w["id"], {}).get("pass")
        and video.get(w["id"], {}).get("pass")
        and audio.get(w["id"], {}).get("pass")
        and hardware.get(w["id"], {}).get("pass")
    ]
    passed_ids = {w["id"] for w in passed_wls}
    sec_diag = {}
    for w in items:
        sec = _workload_section(w)
        rec = sec_diag.setdefault(sec, {"passed": 0, "total": 0})
        rec["total"] += 1
        if w["id"] in passed_ids:
            rec["passed"] += 1
    for rec in sec_diag.values():
        rec["valid"] = (rec["passed"] == rec["total"])
    suspicious_patterns = detect_suspicious_source_patterns(args.source)
    diag = {
        "workloads_total": len(items),
        "workloads_completed": len(completed),
        "workloads_passed": len(passed_wls),
        "sections": sec_diag,
        "public_valid": all(w["id"] in passed_ids for w in pub_items) if pub_items else None,
        "heldout_valid": all(w["id"] in passed_ids for w in ho_items) if ho_items else None,
        **({"generalization_ratio": gen_ratio} if gen_ratio is not None else {}),
        **({"suspicious_source_patterns": suspicious_patterns} if suspicious_patterns else {}),
    }
    if pub_items and all(w["id"] in summary["workloads"] for w in pub_items):
        diag["unverified_public_speedups"] = {
            profile: round(1.0 / _geomean([summary["workloads"][w["id"]]["ratios"][pcfg["metric"]] for w in pub_items]), 6)
            for profile, pcfg in cfg["profiles"].items()
        }
    if passed_wls:
        diag["unverified_passed_speedups"] = {
            profile: round(1.0 / _geomean([summary["workloads"][w["id"]]["ratios"][pcfg["metric"]] for w in passed_wls]), 6)
            for profile, pcfg in cfg["profiles"].items()
        }
    summary["diagnostics"] = diag
    cap_ruler = _build_capability_ruler(
        items, completed, passed_ids, summary, cfg, index, section_weights, gen_ratio,
        toolchain=summary.get("toolchain"),
    )
    if cap_ruler is not None:
        summary["capability_ruler"] = cap_ruler

    for wid, hw in hardware.items():
        if int(hw.get("isv_unauthorized_writes", 0)) > 0:
            _add_tamper(f"{wid}: runtime isv_unauthorized_writes={int(hw['isv_unauthorized_writes'])}")

    failed = [g for g, v in summary["gates"].items() if not v["pass"]]
    if failed:
        return finish("invalid", f"failed gates: {failed}")

    # 4. rewards and unbounded/log speedups, one per profile
    speed_ratios = [summary["workloads"][w["id"]]["ratios"]["cpu_effective_cycles"] for w in items]
    rdp_ratios = [summary["workloads"][w["id"]]["ratios"]["rdp_busy"] for w in items]
    footprint_ratios = [summary["workloads"][w["id"]]["ratios"]["footprint_bytes"] for w in items]
    o2_ref = index.get("o2_reference", {})

    for profile, pcfg in cfg["profiles"].items():
        metric_key = pcfg["metric"]
        ratio_by_id = {w["id"]: summary["workloads"][w["id"]]["ratios"][metric_key] for w in items}
        ratios = [ratio_by_id[w["id"]] for w in items]
        unweighted_geo = _geomean(ratios)
        geo, sec_geos = _section_weighted_geomean(items, ratio_by_id, section_weights)
        entry = {
            "metric": metric_key,
            "geomean_ratio": geo,
            "unweighted_geomean_ratio": unweighted_geo,
        }
        worst = max(ratios)
        worst_id = items[ratios.index(worst)]["id"]
        if worst > 1.0 + pcfg["max_workload_regression"] + 1e-12:
            entry.update(valid=False, reason=f"{metric_key} regressed {100 * (worst - 1):.3g}% on {worst_id} "
                                             f"(limit {100 * pcfg['max_workload_regression']:g}%)")
        elif "speed_budget" in pcfg and max(speed_ratios) > 1.0 + pcfg["speed_budget"] + 1e-12:
            slow_id = items[speed_ratios.index(max(speed_ratios))]["id"]
            entry.update(valid=False, reason=f"frame time regressed {100 * (max(speed_ratios) - 1):.3g}% on {slow_id} "
                                             f"(budget {100 * pcfg['speed_budget']:g}%)")
        elif "rdp_budget" in pcfg and max(rdp_ratios) > 1.0 + pcfg["rdp_budget"] + 1e-12:
            rdp_id = items[rdp_ratios.index(max(rdp_ratios))]["id"]
            entry.update(valid=False, reason=f"rdp_busy regressed {100 * (max(rdp_ratios) - 1):.3g}% on {rdp_id} "
                                             f"(budget {100 * pcfg['rdp_budget']:g}%)")
        elif "footprint_budget" in pcfg and max(footprint_ratios) > 1.0 + pcfg["footprint_budget"] + 1e-12:
            mem_id = items[footprint_ratios.index(max(footprint_ratios))]["id"]
            entry.update(valid=False, reason=f"footprint_bytes regressed {100 * (max(footprint_ratios) - 1):.3g}% on {mem_id} "
                                             f"(budget {100 * pcfg['footprint_budget']:g}%)")
        else:
            entry.update(valid=True)

        # Reward is log-scaled so that 2x, 4x and 8x stay clearly apart:
        # log2(speedup) / reward_log2_scale (default 2.0 = log2(4.0), matching Harbor & verifiers_env).
        # Not capped above; honest invalid/budget-exceeded scores 0.0, tamper scores -1.0 (H-5).
        scale = cfg.get("reward_log2_scale", 2.0)
        entry["speedup"] = round(1.0 / geo, 6) if entry["valid"] and geo > 0 else 0.0
        entry["unweighted_speedup"] = round(1.0 / unweighted_geo, 6) if entry["valid"] and unweighted_geo > 0 else 0.0
        entry["cost_saved"] = round(1.0 - geo, 6) if entry["valid"] else 0.0
        entry["unweighted_cost_saved"] = round(1.0 - unweighted_geo, 6) if entry["valid"] else 0.0
        entry["log2_speedup"] = round(-math.log2(geo), 6) if entry["valid"] and geo > 0 else None
        if tamper_reasons:
            entry["reward"] = -1.0
        elif entry["valid"] and entry["speedup"] > 1.005:
            entry["reward"] = round(max(0.0, entry["log2_speedup"] / scale), 6)
        else:
            entry["reward"] = 0.0

        sec_summary = {}
        has_o2 = bool(o2_ref) and all(w["id"] in o2_ref for w in items)
        o2_sec_geos = {}
        if has_o2:
            o2_ratio_by_id = {
                w["id"]: (summary["workloads"][w["id"]]["metrics"][metric_key] / o2_ref[w["id"]][metric_key]
                          if o2_ref[w["id"]].get(metric_key) else 1.0)
                for w in items
            }
            o2_unweighted_geo = _geomean([o2_ratio_by_id[w["id"]] for w in items])
            o2_geo, o2_sec_geos = _section_weighted_geomean(items, o2_ratio_by_id, section_weights)
            entry["vs_o2_ratio"] = o2_geo
            entry["vs_o2_speedup"] = round(1.0 / o2_geo, 6) if entry["valid"] and o2_geo > 0 else 0.0
            entry["vs_o2_cost_saved"] = round(1.0 - o2_geo, 6) if entry["valid"] else 0.0
            entry["unweighted_vs_o2_speedup"] = (
                round(1.0 / o2_unweighted_geo, 6) if entry["valid"] and o2_unweighted_geo > 0 else 0.0
            )

        for sec, (cnt, wgt, s_geo) in sec_geos.items():
            s_entry = {
                "count": cnt,
                "weight": round(wgt, 6),
                "speedup": round(1.0 / s_geo, 6) if s_geo > 0 else 0.0,
                "cost_saved": round(1.0 - s_geo, 6),
            }
            if sec in o2_sec_geos and o2_sec_geos[sec][2] > 0:
                s_entry["vs_o2_speedup"] = round(1.0 / o2_sec_geos[sec][2], 6)
                s_entry["vs_o2_cost_saved"] = round(1.0 - o2_sec_geos[sec][2], 6)
            sec_summary[sec] = s_entry
        entry["sections"] = sec_summary
        if pub_items and ho_items:
            p_pub_geo = _geomean([ratio_by_id[w["id"]] for w in pub_items])
            p_ho_geo, _ = _section_weighted_geomean(ho_items, {w["id"]: ratio_by_id[w["id"]] for w in ho_items}, section_weights)
            if p_pub_geo > 0 and p_ho_geo > 0:
                entry["generalization_ratio"] = round((1.0 / p_ho_geo) / (1.0 / p_pub_geo), 6)

        summary["rewards"][profile] = entry["reward"]
        summary["speedups"][profile] = entry["speedup"]
        summary["cost_saved"][profile] = entry["cost_saved"]
        summary.setdefault("profiles", {})[profile] = entry
    if tamper_reasons:
        return finish("invalid", f"tamper detected: {tamper_reasons[0]}")
    # F-10: Reconcile top-level status with the primary profile (console) so
    # regression-cap failures do not report top-level status="valid".
    primary_prof = summary.get("profiles", {}).get("console")
    if isinstance(primary_prof, dict) and not primary_prof.get("valid", True):
        return finish("invalid", primary_prof.get("reason", "primary profile budget/regression exceeded"))
    return finish("valid")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("precompute")
    p_pre.add_argument("source")
    p_pre.add_argument("--corpus", required=True)
    p_pre.add_argument("--cache", required=True)
    p_pre.add_argument("--split", default="public", choices=["public", "heldout", "all"])
    p_pre.add_argument("--heldout")
    p_pre.add_argument("--o2-patch")
    p_pre.add_argument("--reuse-roms", action="store_true",
                       help="reuse existing baseline.z64 & variant-roms/*.z64.z when only runner/replays changed")
    p_pre.add_argument("--lazy-variants", action="store_true",
                       help="defer held-out/variant video capture until needed in grade() using --fast-jit")
    p_pre.add_argument("--eager-variants", action="store_true",
                       help="precompute all accepted variant videos upfront even for held-out splits")
    p_pre.add_argument("--seed-public-cache",
                       help="optional existing public reference cache to copy matching public variant videos from")

    p_build = sub.add_parser("build")
    p_build.add_argument("source")
    p_build.add_argument("--config", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--play-smoke", action="store_true", help="retain the linked PLAY=1 ROM")
    p_build.add_argument("--make-uid", type=int, default=None, help="drop privileges to this UID for untrusted make")
    p_build.add_argument("--make-gid", type=int, default=None, help="drop privileges to this GID for untrusted make")

    p_grd = sub.add_parser("grade")
    p_grd.add_argument("source")
    p_grd.add_argument("--corpus", required=True)
    p_grd.add_argument("--cache", required=True)
    p_grd.add_argument("--split", default="public", choices=["public", "heldout", "all"])
    p_grd.add_argument("--heldout")
    p_grd.add_argument("--out", required=True)
    p_grd.add_argument("--built", help="isolated build handoff directory")
    p_grd.add_argument("--workloads", help="comma-separated public workload IDs (local checks only)")
    p_grd.add_argument("--play-smoke", action="store_true", help="require the PLAY=1 ROM to boot and render")

    p_exp = sub.add_parser("export-public")
    p_exp.add_argument("--corpus", required=True)
    p_exp.add_argument("--cache", required=True)
    p_exp.add_argument("--out", required=True)

    p_vrm = sub.add_parser("build-variant-roms")
    p_vrm.add_argument("source")
    p_vrm.add_argument("--corpus", required=True)
    p_vrm.add_argument("--cache", required=True)

    args = ap.parse_args()
    try:
        if args.cmd == "precompute":
            precompute(args)
        elif args.cmd == "build":
            build_submission(args)
        elif args.cmd == "export-public":
            export_public(args)
        elif args.cmd == "build-variant-roms":
            build_variant_roms(args)
        else:
            s = grade(args)
            print(json.dumps({
                "status": s["status"],
                "reason": s.get("reason"),
                "tamper_detected": bool(s.get("tamper_detected", False)),
                **({"tamper_reasons": s["tamper_reasons"]} if s.get("tamper_reasons") else {}),
                **({"failure_attribution": s["failure_attribution"]} if s.get("failure_attribution") else {}),
                **({"failures": s["failures"]} if s.get("failures") else {}),
                **({"fidelity": s["fidelity"]} if s.get("fidelity") else {}),
                "rewards": s["rewards"],
                "speedups": s.get("speedups"),
                "cost_saved": s.get("cost_saved"),
            }, indent=1))
    except GraderError as e:
        print(json.dumps({"status": "grader_error", "reason": str(e)}), file=sys.stderr)
        if args.cmd == "grade":
            pathlib.Path(args.out).mkdir(parents=True, exist_ok=True)
            (pathlib.Path(args.out) / "summary.json").write_text(
                json.dumps({"status": "grader_error", "reason": str(e)}, indent=1))
        sys.exit(3)


if __name__ == "__main__":
    main()
