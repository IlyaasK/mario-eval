#!/usr/bin/env python3
"""Single-source-of-truth spec & threshold parity checker (Mario Eval v5).

Verifies that `grader/thresholds.json`, `sm64/corpus/grader.json`, `README.md`,
`quickstart/task/TASK.md`, and `spec/MEASUREMENT.md` agree verbatim on every
published gate threshold so documentation and grader code can never silently drift.
"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    thresh = json.loads((ROOT / "grader" / "thresholds.json").read_text())
    grader = json.loads((ROOT / "sm64" / "corpus" / "grader.json").read_text())
    errors = []

    if grader.get("version") != thresh["version"]:
        errors.append(f"version mismatch: grader.json={grader.get('version')} != thresholds.json={thresh['version']}")
    for top_k in ("frames", "max_rom_bytes"):
        if grader.get(top_k) != thresh[top_k]:
            errors.append(f"{top_k} mismatch: grader.json={grader.get(top_k)} != thresholds.json={thresh[top_k]}")
    if grader["hardware"]["rdram_bytes"] != thresh["rdram_bytes"]:
        errors.append("rdram_bytes mismatch between grader.json and thresholds.json")

    for section in ("video", "audio", "hardware", "gameplay"):
        g_sec = grader.get(section, {})
        for k, v in thresh[section].items():
            if g_sec.get(k) != v:
                errors.append(f"{section}.{k} mismatch: grader.json={g_sec.get(k)!r} != thresholds.json={v!r}")

    sp_cap = thresh["hardware"]["max_sp_dmem_coherence_errors_per_frame"]
    bad_pct = f"{thresh['video']['max_bad_fraction'] * 100:.2f}%"
    min_ssim = f"{thresh['video']['min_ssim_score']:.2f}"
    min_ssim_f = f"{thresh['video']['min_ssim_frame_score']:.2f}"
    min_snr = f"{int(thresh['audio']['min_snr_db'])} dB"
    min_lm = f"{thresh['audio']['min_logmel_score']:.2f}"

    doc_checks = {
        "README.md": [
            f"sp_dmem_coherence_errors <= {sp_cap} * frames",
            bad_pct,
            min_ssim,
            min_ssim_f,
            min_snr,
            min_lm,
            "4,194,304",
        ],
        "quickstart/task/TASK.md": [
            "4,194,304",
            "-mfix4300",
        ],
        "spec/MEASUREMENT.md": [
            f"<= {sp_cap} * frames",
        ],
    }
    for rel, needles in doc_checks.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            if needle not in text:
                errors.append(f"{rel}: missing canonical threshold string {needle!r}")

    # METR 43x opacity check: agent-visible prompts must NOT leak exact numeric cliff tolerances
    for rel in ("quickstart/task/TASK.md", "harbor/mario-eval/instruction.md"):
        p = ROOT / rel
        if p.is_file():
            txt = p.read_text(encoding="utf-8")
            for cliff in ("0.35%", "0.0035", "0.10%", "0.0010", "40 dB", "1.15 * frames", "actor_radius"):
                if cliff in txt:
                    errors.append(f"{rel}: leaks numeric gate cliff {cliff!r} into agent container (violates METR 43x opacity)")

    if errors:
        for e in errors:
            print(f"PARITY FAIL: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"OK: spec/doc/code threshold parity verified for Mario Eval v{thresh['version']} (sp_dmem={sp_cap}, bad_px<={bad_pct}, ssim>={min_ssim}/{min_ssim_f}, audio>={min_snr}/logmel>={min_lm})")


if __name__ == "__main__":
    main()
