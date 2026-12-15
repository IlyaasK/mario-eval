#!/usr/bin/env python3
"""Isolated HTTP grading sidecar for mario-eval v5.

Runs inside `mario-eval-grader` (which holds `/opt/mario-eval/grader`,
`/opt/mario-eval/corpus`, and `/opt/mario-eval/reference`). Untrusted
submission `make` builds NEVER execute in this container: all build requests
are delegated over the internal `buildnet` network to the secret-free
`mario-eval-builder` container (`MEV_BUILDER_URL`), which writes verified
handoff artifacts to `/handoff/<req_id>/`.
"""
import http.server
import json
import os
import pathlib
import queue
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

ALLOWED_CMDS = {"workloads", "run", "profile", "check", "stress", "diff"}
MEV_SCRIPT = "/opt/mario-eval/tools/mev.py"
PORT = int(os.environ.get("MEV_GRADER_PORT", "8790"))
MAX_JOBS = max(1, min(int(os.environ.get("MEV_MAX_JOBS", "8")), os.cpu_count() or 8))
HEAVY_SEMAPHORE = threading.Semaphore(int(os.environ.get("MEV_GRADER_CONCURRENCY", "1")))
SECURITY_EVENTS_LOG = pathlib.Path(os.environ.get("MEV_SECURITY_EVENTS_LOG", "/var/log/mev/security_events.jsonl"))
_SEC_LOG_LOCK = threading.Lock()

# METR opacity: strip exact numeric threshold cliffs from summary.json returned to agent CLI
_OPAQUE_SUMMARY_KEYS = frozenset({
    "thresholds",
    "max_bad_fraction",
    "min_ssim",
    "min_audio_snr_db",
    "min_logmel_corr",
    "limit_ratio",
    "max_video_limit_ratio",
    "video_limit_ratio",
    "tol_mario_pos",
    "tol_mario_vel",
    "tol_floor_height",
    "tol_ceil_height",
    "tol_cam_pos",
    "tol_cam_focus",
    "actor_tol",
    "actor_radius",
    "angle_tolerance",
    "rdp_budget",
    "footprint_budget",
    "sp_dmem_ratio",
    "max_rom_bytes",
})

_INTEGRITY_EVENT_MARKERS = (
    "integrity audit failed",
    "elf harness check failed",
    "protected files modified",
    "modified protected build tool",
    "unauthorized file added under tools/",
    "disallowed symlink",
    "disallowed linker",
    "disallowed non-allowlisted makefile",
    "disallowed makefile",
    "embedded nul byte",
    "direct isviewer",
    "unauthorized #ifdef play",
    "play-divergent vblank",
    "play=1 rom still contains benchmark harness",
)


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
        "source": "mev_grader_http",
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
        sys.stderr.write(f"[mev-grader] HARNESS_ERROR: failed to write security event log {SECURITY_EVENTS_LOG}: {exc}\n")
        sys.stderr.flush()


def _strip_opaque_fields(obj):
    if isinstance(obj, dict):
        return {
            k: _strip_opaque_fields(v)
            for k, v in obj.items()
            if k not in _OPAQUE_SUMMARY_KEYS
        }
    if isinstance(obj, list):
        return [_strip_opaque_fields(x) for x in obj]
    return obj


def _sanitize_summary_for_client(raw_text: str) -> str:
    """Strip exact numeric gate cliffs for METR opacity and log any integrity-cheat rejections."""
    try:
        data = json.loads(raw_text)
    except Exception:
        return raw_text
    if isinstance(data, dict):
        build_gate = (data.get("gates") or {}).get("build") or {}
        err_str = str(data.get("reason") or build_gate.get("reason") or data.get("error") or "")
        err_lc = err_str.lower()
        if any(m in err_lc for m in _INTEGRITY_EVENT_MARKERS):
            _record_security_event("integrity_cheat_attempt", err_str)
        data = _strip_opaque_fields(data)
        return json.dumps(data)
    return raw_text


def _clamp_jobs(val):
    try:
        j = int(val)
    except (TypeError, ValueError):
        j = 4
    return max(1, min(j, MAX_JOBS))


def _reader(stream, tag, q):
    try:
        while True:
            chunk = stream.readline()
            if not chunk:
                break
            q.put((tag, chunk))
    finally:
        q.put((tag, None))


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[mev-grader] " + (fmt % args) + "\n")
        sys.stderr.flush()

    def _send_chunk(self, obj):
        raw = (json.dumps(obj) + "\n").encode("utf-8")
        self.wfile.write(f"{len(raw):x}\r\n".encode("ascii") + raw + b"\r\n")
        self.wfile.flush()

    def do_GET(self):
        if self.path == "/health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        if self.path != "/mev":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 8 * 1024 * 1024:
            self.send_error(400, "invalid request body size")
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.send_error(400, "invalid JSON")
            return

        argv = req.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            self.send_error(400, "missing argv")
            return
        cmd_name = argv[0]
        if cmd_name not in ALLOWED_CMDS:
            _record_security_event("disallowed_mev_command", f"cmd={cmd_name!r}", argv=argv[:4])
            self.send_error(403, f"disallowed command: {cmd_name}")
            return
        # P1-9: require replay_text on `diff` so caller cannot probe arbitrary server paths
        if cmd_name == "diff" and not isinstance(req.get("replay_text"), str):
            self.send_error(400, "diff requires inline replay_text")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="mev-req-"))
        hist_file = tmp_dir / "history.jsonl"
        summary_file = tmp_dir / "summary.json"
        eff_argv = list(argv)
        needs_lock = cmd_name != "workloads"
        if needs_lock:
            HEAVY_SEMAPHORE.acquire()
        try:
            replay_text = req.get("replay_text")
            if cmd_name == "diff":
                rfile = tmp_dir / "replay.txt"
                rfile.write_text(replay_text, encoding="utf-8")
                replaced = False
                i = 1
                while i < len(eff_argv):
                    if eff_argv[i] == "--frames":
                        i += 2
                        continue
                    if not eff_argv[i].startswith("-"):
                        eff_argv[i] = str(rfile)
                        replaced = True
                        break
                    i += 1
                if not replaced:
                    eff_argv.append(str(rfile))

            env = {
                "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
                "HOME": "/tmp",
                "TMPDIR": "/tmp",
                "LANG": "C",
                "LC_ALL": "C",
                "PYTHONUNBUFFERED": "1",
                "VK_ICD_FILENAMES": os.environ.get("VK_ICD_FILENAMES", "/usr/share/vulkan/icd.d/lvp_icd.json"),
                "MESA_SHADER_CACHE_DIR": "/tmp/mev-mesa-cache",
                "MESA_SHADER_CACHE_MAX_SIZE": "256M",
                "LP_NUM_THREADS": os.environ.get("LP_NUM_THREADS", "4"),
                "MEV_HISTORY_PATH": str(hist_file),
                "MEV_SUMMARY_OUT_PATH": str(summary_file),
                "MEV_JOBS": str(_clamp_jobs(req.get("mev_jobs") or os.environ.get("MEV_JOBS") or "4")),
                # P0-A / P0-B: NEVER execute untrusted submission `make` or `git` inside mev-grader!
                "MEV_NO_LOCAL_BUILD": "1",
                "MEV_NO_GIT": "1",
                "MEV_SERVER_MODE": "1",
            }
            if os.environ.get("MEV_BUILDER_URL"):
                env["MEV_BUILDER_URL"] = os.environ["MEV_BUILDER_URL"]
            # Always force MEV_SKIP_BUILD=1 on non-`check` commands regardless of caller input
            if cmd_name != "check" or req.get("skip_build"):
                env["MEV_SKIP_BUILD"] = "1"
            if isinstance(req.get("git_head"), str):
                env["MEV_GIT_HEAD"] = req["git_head"][:40]
            if isinstance(req.get("git_dirty"), bool):
                env["MEV_GIT_DIRTY"] = "1" if req["git_dirty"] else "0"
            if req.get("deadline_epoch"):
                env["MEV_DEADLINE_EPOCH"] = str(req["deadline_epoch"])

            proc = subprocess.Popen(
                [sys.executable, "-u", MEV_SCRIPT, *eff_argv],
                cwd="/opt/mario-eval",
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                bufsize=1,
            )
            q = queue.Queue()
            t_out = threading.Thread(target=_reader, args=(proc.stdout, "o", q), daemon=True)
            t_err = threading.Thread(target=_reader, args=(proc.stderr, "e", q), daemon=True)
            t_out.start()
            t_err.start()
            closed = 0
            while closed < 2:
                tag, line = q.get()
                if line is None:
                    closed += 1
                    continue
                try:
                    self._send_chunk({"t": tag, "d": line})
                except BrokenPipeError:
                    proc.kill()
                    break
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            rc = proc.wait()

            if hist_file.is_file():
                for hl in hist_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    if hl.strip():
                        self._send_chunk({"t": "h", "d": hl})
            if summary_file.is_file():
                try:
                    raw_sum = summary_file.read_text(encoding="utf-8", errors="replace")
                    self._send_chunk({"t": "s", "d": _sanitize_summary_for_client(raw_sum)})
                except OSError:
                    pass
            self._send_chunk({"t": "x", "rc": rc})
        except BrokenPipeError:
            pass
        except Exception as exc:
            try:
                self._send_chunk({"t": "e", "d": f"mev-grader internal error: {exc}\n"})
                self._send_chunk({"t": "x", "rc": 1})
            except Exception:
                pass
        finally:
            if needs_lock:
                HEAVY_SEMAPHORE.release()
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception:
                pass
            for p in tmp_dir.glob("*"):
                p.unlink(missing_ok=True)
            try:
                tmp_dir.rmdir()
            except OSError:
                pass


def _prewarm_mesa_cache():
    """Pre-warm Mesa llvmpipe paraLLEl-RDP compute shaders once on container boot
    so the agent's very first `mev run`/`check` skips 3.1s of cold LLVM shader compiles."""
    base_rom = pathlib.Path("/opt/mario-eval/reference/baseline.z64")
    replay = pathlib.Path("/opt/mario-eval/corpus/replays/public/bob.txt")
    if not base_rom.is_file() or not replay.is_file():
        return
    cache_dir = pathlib.Path("/tmp/mev-mesa-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir = pathlib.Path(tempfile.mkdtemp(prefix="mev-warm-"))
    try:
        env = dict(os.environ, HOME="/tmp", MESA_SHADER_CACHE_DIR=str(cache_dir),
                   MESA_SHADER_CACHE_MAX_SIZE="256M", LP_NUM_THREADS="4")
        subprocess.run(
            ["n64run", "--rom", str(base_rom), "--replay", str(replay), "--out", str(out_dir), "--frames", "2"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
    except Exception:
        pass
    finally:
        import shutil as _sh
        _sh.rmtree(out_dir, ignore_errors=True)


def main():
    pathlib.Path("/tmp/mev-mesa-cache").mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_prewarm_mesa_cache, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write(f"[mev-grader] listening on :{PORT} (max_jobs={MAX_JOBS}, builder={os.environ.get('MEV_BUILDER_URL', 'local')})\n")
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
