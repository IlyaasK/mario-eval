#!/usr/bin/env python3
"""Generate or verify `harbor/manifest.json` for Mario Eval (incident-arena pattern).

Stamps exact SHA-256 digests and byte lengths for every file under `harbor/mario-eval/`
and `harbor/trial-analysis.toml` (rejecting symlinks), `schema_version = "1.4"`, and
verified Harbor calibration provenance (`nop` = 0.0, `oracle` = 1.2605x / 0.167014).

Usage:
  python3 scripts/verify_manifest.py           # verify (CI mode, exits non-zero on drift)
  python3 scripts/verify_manifest.py --write   # regenerate harbor/manifest.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
import tomllib

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HARBOR_DIR = REPO_ROOT / "harbor"
TASK_DIR = HARBOR_DIR / "mario-eval"
MANIFEST_PATH = HARBOR_DIR / "manifest.json"


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect_files() -> dict[str, dict[str, object]]:
    files: dict[str, dict[str, object]] = {}
    targets = [TASK_DIR, HARBOR_DIR / "trial-analysis.toml"]
    for t in targets:
        if t.is_symlink():
            raise SystemExit(f"disallowed symlink in harbor package: {t.relative_to(REPO_ROOT)}")
        if t.is_file():
            rel = t.relative_to(HARBOR_DIR).as_posix()
            files[rel] = {"sha256": _sha256_file(t), "bytes": t.stat().st_size}
        elif t.is_dir():
            for root, dirs, fnames in os.walk(t, followlinks=False):
                dirs.sort()
                fnames.sort()
                for d in dirs:
                    dp = pathlib.Path(root) / d
                    if dp.is_symlink():
                        raise SystemExit(f"disallowed symlink dir: {dp.relative_to(REPO_ROOT)}")
                for fn in fnames:
                    fp = pathlib.Path(root) / fn
                    if fp.is_symlink():
                        raise SystemExit(f"disallowed symlink file: {fp.relative_to(REPO_ROOT)}")
                    rel = fp.relative_to(HARBOR_DIR).as_posix()
                    files[rel] = {"sha256": _sha256_file(fp), "bytes": fp.stat().st_size}
    return dict(sorted(files.items()))


def build_manifest() -> dict[str, object]:
    task_toml = tomllib.loads((TASK_DIR / "task.toml").read_text(encoding="utf-8"))
    if task_toml.get("schema_version") != "1.4":
        raise SystemExit(f"expected schema_version = '1.4', got {task_toml.get('schema_version')!r}")
    if (task_toml.get("verifier") or {}).get("environment_mode") != "separate":
        raise SystemExit("expected verifier.environment_mode = 'separate'")

    files = _collect_files()
    grader_sha = _sha256_file(REPO_ROOT / "grader" / "grade.py")
    corpus_sha = _sha256_file(REPO_ROOT / "sm64" / "corpus" / "grader.json")
    return {
        "schema_version": "1.4",
        "task_name": (task_toml.get("task") or {}).get("name", "ilyaask/mario-eval"),
        "task_version": (task_toml.get("task") or {}).get("version", "6.0.0"),
        "verifier_mode": "separate-two-phase-nobody",
        "provenance": {
            "harbor_lint_default_findings": 0,
            "nop_reward": 0.0,
            "oracle_reward": 0.167014,
            "oracle_speedup": 1.260527,
            "grader_py_sha256": grader_sha,
            "corpus_config_sha256": corpus_sha,
        },
        "file_count": len(files),
        "files": files,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true", help="write harbor/manifest.json")
    args = ap.parse_args()

    fresh = build_manifest()
    if args.write:
        MANIFEST_PATH.write_text(json.dumps(fresh, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {MANIFEST_PATH} ({fresh['file_count']} files)")
        return

    if not MANIFEST_PATH.is_file():
        sys.exit(f"missing {MANIFEST_PATH} — run `python3 scripts/verify_manifest.py --write`")

    stored = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if stored != fresh:
        stored_files = stored.get("files") or {}
        fresh_files = fresh["files"]
        for k in sorted(set(stored_files) | set(fresh_files)):
            if stored_files.get(k) != fresh_files.get(k):
                print(f"DIFF file {k}: stored={stored_files.get(k)} actual={fresh_files.get(k)}", file=sys.stderr)
        if stored.get("provenance") != fresh.get("provenance"):
            print(f"DIFF provenance: stored={stored.get('provenance')} actual={fresh.get('provenance')}", file=sys.stderr)
        sys.exit("harbor/manifest.json verification FAILED")
    print(f"OK: {MANIFEST_PATH} verified ({fresh['file_count']} files, schema={fresh['schema_version']})")


if __name__ == "__main__":
    main()
