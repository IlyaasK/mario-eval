#!/usr/bin/env bash
# Mario Eval v5 OMP harness wrapper:
#   - Enforces 120s SSE stream idle timeout (prevents 900s silent NIM hangs)
#   - Real-time tool-call loop breaker (breaks >=5 identical or 2-step alternating
#     tool calls in the last 10 calls, e.g. Mistral Large 4's 2,168x grep loop)
#   - Malformed text tool-call detector (breaks >=4 consecutive leaked
#     `bash{"name":...` text blobs without real tool execution)
#   - Strips bloated `details.trace` fields from JSON output (-68% log bytes)
#   - Cleans up entire child process group on exit (zero leaked daemons)
set -euo pipefail

export OMP_STREAM_TIMEOUT_MS="${OMP_STREAM_TIMEOUT_MS:-120000}"
export OPENAI_TIMEOUT="${OPENAI_TIMEOUT:-120000}"

python3 - "$@" <<'PY'
import collections, json, os, re, signal, subprocess, sys, time

cmd = sys.argv[1:]
if not cmd:
    sys.exit(2)

LOOP_WINDOW = int(os.environ.get("MEV_OMP_LOOP_WINDOW", "10"))
LOOP_REPEAT_MAX = int(os.environ.get("MEV_OMP_LOOP_REPEAT_MAX", "5"))
MALFORMED_MAX = int(os.environ.get("MEV_OMP_MALFORMED_MAX", "4"))
IDLE_TIMEOUT_S = int(os.environ.get("MEV_OMP_IDLE_TIMEOUT_S", "180"))

MALFORMED_RE = re.compile(r'(?:bash|read|edit|write|grep)\s*\{\s*"(?:name|command|path)"', re.I)

proc = subprocess.Popen(
    cmd,
    stdout=subprocess.PIPE,
    stderr=sys.stderr,
    text=True,
    errors="replace",
    bufsize=1,
    start_new_session=True,
)


def _kill_group():
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass


def _on_sig(signum, _frame):
    _kill_group()
    sys.exit(128 + signum)


signal.signal(signal.SIGTERM, _on_sig)
signal.signal(signal.SIGINT, _on_sig)

recent_calls = collections.deque(maxlen=LOOP_WINDOW)
malformed_streak = 0
forced_rc = None

try:
    for line in proc.stdout:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except Exception:
                sys.stdout.write(line)
                sys.stdout.flush()
                continue

            # Strip bloated details.trace AST dumps (-68.6% disk usage on omp runs)
            if isinstance(obj, dict):
                det = obj.get("details")
                if isinstance(det, dict) and "trace" in det:
                    det.pop("trace", None)
                res = obj.get("result")
                if isinstance(res, dict) and isinstance(res.get("details"), dict) and "trace" in res["details"]:
                    res["details"].pop("trace", None)

                t = obj.get("type")
                if t == "tool_execution_start":
                    tname = str(obj.get("toolName") or "")
                    targs = json.dumps(obj.get("args") or {}, sort_keys=True)
                    sig = f"{tname}:{targs[:400]}"
                    recent_calls.append(sig)
                    malformed_streak = 0
                    counts = collections.Counter(recent_calls)
                    top_cnt = counts.most_common(1)[0][1] if counts else 0
                    # Also catch 2-step alternating loops (A,B,A,B,A,B,A,B)
                    alt_loop = (
                        len(recent_calls) >= 8
                        and len(set(list(recent_calls)[-8:])) <= 2
                    )
                    if top_cnt >= LOOP_REPEAT_MAX or alt_loop:
                        sys.stderr.write(
                            f"[omp-wrapper] loop breaker triggered: repeated/alternating tool call ({sig[:120]})\n"
                        )
                        sys.stderr.flush()
                        _kill_group()
                        forced_rc = 42
                        break
                elif t == "message_end":
                    msg = obj.get("message") or {}
                    if msg.get("role") == "assistant":
                        content = msg.get("content") or []
                        has_tool = any(isinstance(c, dict) and c.get("type") in ("toolCall", "tool_use") for c in content)
                        text_parts = " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
                        if not has_tool and MALFORMED_RE.search(text_parts):
                            malformed_streak += 1
                            if malformed_streak >= MALFORMED_MAX:
                                sys.stderr.write(
                                    f"[omp-wrapper] malformed tool-call streak ({malformed_streak}); restarting session\n"
                                )
                                sys.stderr.flush()
                                _kill_group()
                                forced_rc = 43
                                break
                        elif has_tool:
                            malformed_streak = 0

            sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        else:
            sys.stdout.write(line)
            sys.stdout.flush()
finally:
    _kill_group()

rc = proc.wait()
sys.exit(forced_rc if forced_rc is not None else rc)
PY
