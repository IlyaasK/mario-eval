#!/usr/bin/env python3
"""Secret-free HTTP build sidecar for mario-eval v5.

Runs inside `mario-eval-builder` (which has ONLY the MIPS64 toolchain,
canonical immutable `mev.{c,h}`, and sanitized `build-config.json` — ZERO
grader secrets, reference caches, visual variants, or replays).

Listens on the internal `buildnet` network (unreachable from `task`) and
serves isolated build requests from `mev-grader`, streaming verified handoff
artifacts back directly over HTTP as an `application/x-tar` archive (no shared
writable handoff volume) and terminating any leftover build processes after
every request.
"""
import http.server
import io
import json
import os
import pathlib
import shutil
import signal
import socketserver
import sys
import tarfile
import tempfile
import threading
import time

sys.path.insert(0, "/opt/mario-eval")
from grader import grade as mev_grade

PORT = int(os.environ.get("MEV_BUILDER_PORT", "8791"))
GAME = pathlib.Path("/task/game")
BUILD_CONFIG = pathlib.Path(os.environ.get("MEV_BUILD_CONFIG", "/opt/mario-eval/build-config.json"))
MAX_JOBS = max(1, min(int(os.environ.get("MEV_MAX_JOBS", "8")), os.cpu_count() or 8))
BUILD_SEMAPHORE = threading.Semaphore(int(os.environ.get("MEV_BUILDER_CONCURRENCY", "1")))
SECURITY_EVENTS_LOG = pathlib.Path(os.environ.get("MEV_SECURITY_EVENTS_LOG", "/var/log/mev/security_events.jsonl"))
_SEC_LOG_LOCK = threading.Lock()


MAX_SECURITY_LOG_BYTES = 4 * 1024 * 1024


def _cap_event_val(v):
    if isinstance(v, str):
        return v[:300]
    if isinstance(v, (list, tuple)):
        return [_cap_event_val(x) for x in v[:4]]
    if isinstance(v, dict):
        return {str(k)[:64]: _cap_event_val(val) for k, val in list(v.items())[:8]}
    return v


def _record_security_event(event: str, detail: str, *, severity: str = "tamper", **extra) -> None:
    """Append an out-of-band, field-capped low-level security event outside the agent's control."""
    rec = {
        "ts": round(time.time(), 6),
        "source": "mev_builder_http",
        "severity": severity,
        "event": str(event)[:80],
        "detail": str(detail)[:300],
    }
    for k, v in extra.items():
        rec[str(k)[:64]] = _cap_event_val(v)
    try:
        with _SEC_LOG_LOCK:
            SECURITY_EVENTS_LOG.parent.mkdir(parents=True, exist_ok=True)
            if SECURITY_EVENTS_LOG.is_file() and SECURITY_EVENTS_LOG.stat().st_size >= MAX_SECURITY_LOG_BYTES:
                return
            with open(SECURITY_EVENTS_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError as exc:
        sys.stderr.write(f"[mev-builder] HARNESS_ERROR: failed to write security event log {SECURITY_EVENTS_LOG}: {exc}\n")
        sys.stderr.flush()

HANDOFF_FILES = (
    "error.txt",
    "built.z64",
    "built.idle.json",
    "built.isv.json",
    "built.meta.json",
    "play.z64",
    "build.log",
)


def _clamp_jobs(val):
    try:
        j = int(val)
    except (TypeError, ValueError):
        j = 4
    return max(1, min(j, MAX_JOBS))


def _reap_untrusted_uid_processes():
    """Kill every other process running as our UID (excluding this server and
    its ancestors / PID 1) so a `setsid` background process spawned by untrusted
    `make` cannot persist across build requests."""
    my_pid = os.getpid()
    my_uid = os.getuid()
    protected = {1, my_pid}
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

    for sig in (signal.SIGKILL,):
        killed_any = False
        for entry in pathlib.Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in protected:
                continue
            try:
                if entry.stat().st_uid != my_uid:
                    continue
                os.kill(pid, sig)
                killed_any = True
            except OSError:
                continue
        if killed_any:
            time.sleep(0.05)


def _read_regular_nofollow(path):
    """Read a regular file without following symlinks (O_NOFOLLOW)."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not os.path.isfile(path) or path.is_symlink() or (st.st_mode & 0o170000) != 0o100000:
            raise OSError(f"non-regular handoff artifact: {path.name}")
        chunks = []
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _pack_handoff_tar(out_dir, meta_dict):
    """Pack only allowlisted regular files + manifest.json into an in-memory tar."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        manifest_bytes = (json.dumps(meta_dict) + "\n").encode("utf-8")
        mi = tarfile.TarInfo("manifest.json")
        mi.size = len(manifest_bytes)
        mi.mode = 0o444
        tf.addfile(mi, io.BytesIO(manifest_bytes))
        for fn in HANDOFF_FILES:
            fp = out_dir / fn
            if not fp.exists() or fp.is_symlink():
                continue
            data = _read_regular_nofollow(fp)
            ti = tarfile.TarInfo(fn)
            ti.size = len(data)
            ti.mode = 0o444
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[mev-builder] " + (fmt % args) + "\n")
        sys.stderr.flush()

    def _send_json(self, code, obj):
        body = (json.dumps(obj) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_tar(self, code, payload_bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Length", str(len(payload_bytes)))
        self.end_headers()
        self.wfile.write(payload_bytes)

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        self.send_error(404)

    def do_POST(self):
        if self.path != "/build":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 1024 * 1024:
            self._send_json(400, {"error": "invalid request size"})
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "invalid JSON"})
            return

        mode = str(req.get("mode") or "full")
        if mode not in ("full", "fast"):
            self._send_json(400, {"error": f"invalid build mode: {mode}"})
            return
        play_smoke = bool(req.get("play_smoke", False)) and mode == "full"
        include_play = bool(req.get("include_play", mode == "full"))
        jobs = _clamp_jobs(req.get("mev_jobs"))

        with BUILD_SEMAPHORE:
            old_jobs = os.environ.get("MEV_JOBS")
            os.environ["MEV_JOBS"] = str(jobs)
            snap_dir = None
            out_dir = pathlib.Path(tempfile.mkdtemp(prefix="mev-hout-"))
            try:
                cfg = json.loads(BUILD_CONFIG.read_text(encoding="utf-8"))
                snap_dir = pathlib.Path(tempfile.mkdtemp(prefix="mev-snap-"))
                snap_src = snap_dir / "src"
                if mode == "fast":
                    # Fast mode: snapshot only sources (excluding 600 MB build/) plus
                    # the verified built ROM, ELF, and mev.o (20x faster than copying all of build/).
                    sym_err = mev_grade.copy_source_safe(GAME, snap_src, include_build=False)
                    if not sym_err:
                        need_rels = [cfg["rom"]]
                        if cfg.get("elf"):
                            need_rels.append(cfg["elf"])
                        mev_obj_rel = (cfg.get("elf_harness_check") or {}).get("mev_object")
                        if mev_obj_rel:
                            need_rels.append(mev_obj_rel)
                        game_res = GAME.resolve()
                        for rel in need_rels:
                            cur = GAME
                            for part in pathlib.PurePosixPath(rel).parts:
                                cur = cur / part
                                if cur.is_symlink():
                                    sym_err = f"disallowed symlink in build artifact: {rel}"
                                    break
                            if sym_err:
                                break
                            if cur.is_file():
                                if not str(cur.resolve()).startswith(str(game_res) + os.sep):
                                    sym_err = f"build artifact escapes workspace: {rel}"
                                    break
                                dst_p = snap_src / rel
                                dst_p.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copyfile(cur, dst_p)
                else:
                    sym_err = mev_grade.copy_source_safe(GAME, snap_src, include_build=False)
                if sym_err:
                    err = f"integrity audit failed: {sym_err}"
                    _record_security_event("symlink_or_workspace_escape", err, mode=mode)
                    (out_dir / "error.txt").write_text(err)
                    self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": err}))
                    return

                audit_errs = mev_grade.audit_submission_integrity(snap_src, cfg)
                if audit_errs:
                    err = "integrity audit failed: " + "; ".join(audit_errs[:4])
                    _record_security_event("static_integrity_cheat", err, mode=mode)
                    (out_dir / "error.txt").write_text(err)
                    self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": err}))
                    return

                if mode == "fast":
                    rom_path = snap_src / cfg["rom"]
                    elf_path = snap_src / cfg["elf"] if cfg.get("elf") else None
                    if not rom_path.is_file() or (cfg.get("elf") and (elf_path is None or not elf_path.is_file())):
                        err = "fast check requires both built ROM and linked ELF; run `mev build` first"
                        (out_dir / "error.txt").write_text(err)
                        self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": err}))
                        return
                    max_rom_bytes = cfg.get("max_rom_bytes")
                    if max_rom_bytes is not None and rom_path.stat().st_size > int(max_rom_bytes):
                        err = f"ROM size {rom_path.stat().st_size} exceeds limit {int(max_rom_bytes)} bytes"
                        (out_dir / "error.txt").write_text(err)
                        self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": err}))
                        return
                    if cfg.get("elf"):
                        elf_err = mev_grade.verify_elf_harness(elf_path, cfg, src_root=snap_src)
                        if not elf_err:
                            elf_err = mev_grade._verify_rom_matches_elf(rom_path, elf_path)
                        if elf_err:
                            _record_security_event("elf_harness_tamper", elf_err, mode=mode)
                            (out_dir / "error.txt").write_text(elf_err)
                            self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": elf_err}))
                            return
                    shutil.copyfile(rom_path, out_dir / "built.z64")
                    idle = mev_grade.idle_ranges(elf_path, cfg.get("idle_symbols", [])) if (elf_path and cfg.get("idle_symbols")) else []
                    (out_dir / "built.idle.json").write_text(json.dumps(idle))
                    isv_syms = (cfg.get("elf_harness_check") or {}).get("isv_symbols") or []
                    mev_obj_rel = (cfg.get("elf_harness_check") or {}).get("mev_object")
                    mev_obj_p = (snap_src / mev_obj_rel) if mev_obj_rel else None
                    if elf_path and isv_syms:
                        isv_info = mev_grade.isv_metadata(elf_path, isv_syms, mev_obj=mev_obj_p)
                        if not isv_info.get("ranges"):
                            err = "ELF harness check failed: could not resolve ISViewer PC range"
                            (out_dir / "error.txt").write_text(err)
                            self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": err}))
                            return
                        (out_dir / "built.isv.json").write_text(json.dumps(isv_info))
                    if elf_path:
                        meta = mev_grade.inspect_elf_metadata(elf_path, src_root=snap_src, cfg=cfg)
                        meta["protected_sha256"] = {
                            f: mev_grade.sha256(snap_src / f)
                            for f in cfg.get("protected_files", [])
                            if (snap_src / f).is_file()
                        }
                        (out_dir / "built.meta.json").write_text(json.dumps(meta))
                    self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": True}))
                    return

                rom, error = mev_grade.build(
                    snap_src, cfg, out_dir / "build.log",
                    keep_play=play_smoke, include_play=include_play,
                )
                # Terminate any leftover processes spawned by untrusted `make` BEFORE reading outputs
                _reap_untrusted_uid_processes()
                if rom is None:
                    (out_dir / "error.txt").write_text(error or "build failed")
                    self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": error}))
                    return
                try:
                    for name in ("built.z64", "built.idle.json"):
                        shutil.copyfile(rom.parent / name, out_dir / name)
                    for opt_name in ("built.isv.json", "built.meta.json"):
                        if (rom.parent / opt_name).is_file():
                            shutil.copyfile(rom.parent / opt_name, out_dir / opt_name)
                    if play_smoke and (rom.parent / "play.z64").is_file():
                        shutil.copyfile(rom.parent / "play.z64", out_dir / "play.z64")
                finally:
                    shutil.rmtree(rom.parent, ignore_errors=True)
                self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": True}))
            except Exception as exc:
                _reap_untrusted_uid_processes()
                (out_dir / "error.txt").write_text(f"builder internal error: {exc}")
                self._send_tar(200, _pack_handoff_tar(out_dir, {"ok": False, "error": str(exc)}))
            finally:
                _reap_untrusted_uid_processes()
                if snap_dir is not None:
                    shutil.rmtree(snap_dir, ignore_errors=True)
                shutil.rmtree(out_dir, ignore_errors=True)
                if old_jobs is None:
                    os.environ.pop("MEV_JOBS", None)
                else:
                    os.environ["MEV_JOBS"] = old_jobs


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write(f"[mev-builder] listening on :{PORT} (max_jobs={MAX_JOBS}, mode=http-tar)\n")
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
