#!/usr/bin/env python3
"""Isolated HTTP grading sidecar for mario-eval v4.3+.

Runs inside the `mario-eval-grader` container (which holds `/opt/mario-eval/grader`,
`/opt/mario-eval/corpus`, and `/opt/mario-eval/reference`) with `/task` mounted
read-only from the agent's task workspace. The agent container (`mario-eval-task`)
never mounts or contains grader code, `grader.json`, `baseline.z64`, or the
accepted visual variant ROMs; it only invokes `/usr/local/bin/mev` (`mev_client.py`),
which talks to this sidecar over the internal sandbox network.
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

ALLOWED_CMDS = {"workloads", "run", "profile", "check", "stress", "diff"}
MEV_SCRIPT = "/opt/mario-eval/tools/mev.py"
PORT = int(os.environ.get("MEV_GRADER_PORT", "8790"))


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
            self.send_error(403, f"disallowed command: {cmd_name}")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="mev-req-"))
        hist_file = tmp_dir / "history.jsonl"
        eff_argv = list(argv)
        try:
            replay_text = req.get("replay_text")
            if cmd_name == "diff" and isinstance(replay_text, str):
                rfile = tmp_dir / "replay.txt"
                rfile.write_text(replay_text, encoding="utf-8")
                # Replace the positional replay path argument (first non-flag arg after 'diff')
                i = 1
                while i < len(eff_argv):
                    if eff_argv[i] == "--frames":
                        i += 2
                        continue
                    if not eff_argv[i].startswith("-"):
                        eff_argv[i] = str(rfile)
                        break
                    i += 1

            env = {
                "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
                "HOME": "/tmp",
                "TMPDIR": "/tmp",
                "LANG": "C",
                "LC_ALL": "C",
                "PYTHONUNBUFFERED": "1",
                "VK_ICD_FILENAMES": os.environ.get("VK_ICD_FILENAMES", "/usr/share/vulkan/icd.d/lvp_icd.json"),
                "MEV_HISTORY_PATH": str(hist_file),
                "MEV_JOBS": str(req.get("mev_jobs") or os.environ.get("MEV_JOBS") or "4"),
            }
            if req.get("skip_build"):
                env["MEV_SKIP_BUILD"] = "1"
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


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write(f"[mev-grader] listening on :{PORT}\n")
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
